from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import requests

from sub_auto_router.feedback import COOLDOWN_OUTCOMES, MAX_RETRY_AFTER_SECONDS
from sub_auto_router.headless import subscription_env


@dataclass(frozen=True)
class OrcaOptions:
    profile: str
    router_url: str
    router_token: str = ""
    binary: str = ""
    worktree: str = "current"
    environment: str = "local"
    mode: str = "agent"
    prompt: str | None = None
    task: str | None = None
    retry_of: str | None = None
    exclude_provider: str | None = None
    timeout: float = 90.0


class OrcaBridgeError(RuntimeError):
    pass


def resolve_orca_binary() -> str:
    configured = os.environ.get("ORCA_CLI_COMMAND")
    if configured:
        return configured
    if os.environ.get("ORCA_DEV_REPO_ROOT"):
        return "orca-dev"
    return "orca-ide" if sys.platform.startswith("linux") else "orca"


def _call_orca(
    command: list[str], *, input_text: str | None, timeout: float,
) -> tuple[int, dict[str, Any]]:
    env = subscription_env()
    env.pop("ORCA_PAIRING_CODE", None)
    env.pop("ORCA_REMOTE_PAIRING", None)
    kwargs = {"stdin": subprocess.DEVNULL} if input_text is None else {"input": input_text}
    try:
        result = subprocess.run(
            command, **kwargs, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, env=env, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise OrcaBridgeError("Orca command timed out. Check Orca before submitting another launch.") from exc
    except OSError as exc:
        raise OrcaBridgeError(f"Could not execute Orca: {exc.strerror}") from exc
    try:
        reply = json.loads(result.stdout)
        if isinstance(reply, dict):
            return result.returncode, reply
    except ValueError:
        pass
    raise OrcaBridgeError("Orca did not return a JSON receipt. Check Orca before submitting another launch.")


def _post(client: requests.Session, opts: OrcaOptions, path: str, data: dict[str, Any]) -> dict[str, Any]:
    try:
        response = client.post(
            opts.router_url.rstrip("/") + path, json=data, timeout=opts.timeout, allow_redirects=False,
        )
    except requests.RequestException as exc:
        raise OrcaBridgeError(f"Router request {path} failed ({type(exc).__name__})") from exc
    if not 200 <= response.status_code < 300:
        raise OrcaBridgeError(f"Router rejected {path} (HTTP {response.status_code})")
    try:
        payload = response.json()
        if isinstance(payload, dict):
            return payload
    except ValueError:
        pass
    raise OrcaBridgeError(f"Router returned invalid JSON for {path}")


def _launch_args(opts: OrcaOptions, agent: dict[str, str]) -> tuple[list[str], str | None]:
    launch = ["--agent", agent["agent"], "--worktree", opts.worktree, "--model", agent["model"]]
    if agent.get("effort"):
        launch.extend(["--effort", agent["effort"]])
    launcher = [opts.binary or resolve_orca_binary()]
    if opts.mode == "agent":
        command = launcher + [
            "agent", "launch", "--json", "--environment", opts.environment,
            "--prompt", opts.prompt or "",
        ]
        return command + launch, None

    command = launcher + ["orchestration", "worker-start", "--environment", "local", "--json", "--full"]
    if opts.environment != "local":
        command.extend(["--on", opts.environment])
    if opts.task:
        command.extend(["--task", opts.task])
        if opts.retry_of:
            command.extend(["--retry-of", opts.retry_of])
        stdin = None
    else:
        command.extend(["--spec-file", "-"])
        stdin = opts.prompt
    command.extend(["--timeout-ms", str(max(1, int(opts.timeout * 1000)))])
    return command + launch, stdin


def _confirmed_rejection(receipt: dict[str, Any]) -> tuple[str, int | None] | None:
    """Only authorize fallback when an Orca response rules out a started attempt."""
    if receipt.get("ok") is not False or receipt.get("result"):
        return None
    error = receipt.get("error")
    if not isinstance(error, dict):
        return None
    data = error.get("data") or {}
    if not isinstance(data, dict) or any(data.get(key) for key in (
        "operationId", "requestId", "dispatchId", "taskId", "handle", "effects", "residualResources",
    )):
        return None
    code = error.get("code")
    if code in ("capability_unsupported", "agent_not_installed"):
        return "execution_error", None
    if data.get("started") is not False:
        return None
    status = data.get("status")
    outcome = {
        "rate_limit": "rate_limit", "quota_exhausted": "quota_exhausted",
        "auth_expired": "auth_expired", "authentication_required": "auth_expired",
    }.get(code if isinstance(code, str) else "") or {401: "auth_expired", 429: "rate_limit"}.get(
        status if type(status) is int else 0
    )
    if not outcome:
        return None
    retry_after = data.get("retryAfterSeconds")
    if type(retry_after) is not int or not 1 <= retry_after <= MAX_RETRY_AFTER_SECONDS:
        retry_after = None
    return outcome, retry_after


def _started(mode: str, returncode: int, receipt: dict[str, Any]) -> bool:
    if returncode != 0 or receipt.get("ok") is not True:
        return False
    result = receipt.get("result") or {}
    if mode == "worker":
        return result.get("state") == "ready" and bool(result.get("dispatchId"))
    launch = result.get("launch") or result
    delivery = (launch.get("prompt") or {}).get("outcome")
    if delivery in ("rejected", "refused", "failed", "unknown", "outcome_unknown"):
        return False
    return bool((launch.get("outcome") or {}).get("handle") or result.get("agentTerminalHandle"))


def _validate(opts: OrcaOptions) -> None:
    parsed = urlsplit(opts.router_url)
    if (
        parsed.scheme not in {"http", "https"} or not parsed.hostname
        or parsed.username is not None or parsed.query or parsed.fragment
    ):
        raise ValueError("Set a valid HTTP(S) router URL without credentials, query or fragment")
    if not math.isfinite(opts.timeout) or opts.timeout <= 0:
        raise ValueError("timeout must be a positive number of seconds")
    if opts.environment != "local" and opts.worktree in {"current", "active"}:
        raise ValueError("Select an existing worktree explicitly for the paired environment")
    if opts.worktree in {"new-child", "new-top-level"}:
        raise ValueError("Select an existing Orca worktree")
    if opts.mode == "agent" and (opts.task or opts.retry_of):
        raise ValueError("--task and --retry-of require --mode worker")
    if opts.retry_of and not opts.task:
        raise ValueError("--retry-of requires --task")
    if opts.task and opts.prompt is not None:
        raise ValueError("An existing task already has its own spec")
    if not opts.task and not (opts.prompt or "").strip():
        raise ValueError("A prompt or an existing task is required")


def route_to_orca(opts: OrcaOptions) -> dict[str, Any]:
    _validate(opts)
    binary = opts.binary or resolve_orca_binary()
    result: dict[str, Any] = {"profile": opts.profile, "selected": None, "started": False, "attempts": []}
    exclude = opts.exclude_provider
    agents: set[str] | None = None

    with requests.Session() as client:
        client.trust_env = False
        if opts.router_token:
            client.headers["Authorization"] = f"Bearer {opts.router_token}"

        for attempt in range(1 if exclude else 2):
            pick = {"profile": opts.profile, "execution": "orca"}
            if exclude:
                pick["exclude_provider"] = exclude
            decision = _post(client, opts, "/api/pick", pick)
            candidate = decision.get("selected")
            result.update(selected=candidate, skipped=decision.get("skipped", []))
            if candidate is None:
                return result | {"error": "No eligible Orca candidate in this profile"}
            agent = (decision.get("execution") or {}).get("orca")
            if not agent:
                raise OrcaBridgeError("Router did not return Orca execution parameters")

            if agents is None:
                code, installed = _call_orca(
                    [binary, "agent", "installed", "--json", "--environment", opts.environment,
                     "--worktree", opts.worktree],
                    input_text=None, timeout=opts.timeout,
                )
                if code != 0 or installed.get("ok") is not True:
                    return result | {"error": "Orca agent discovery failed", "receipt": installed}
                agents = {row["id"] for row in installed["result"]["agents"]}

            provider = candidate["provider"]
            result["attempts"].append(provider)
            if agent["agent"] not in agents:
                receipt = {"error": {"code": "agent_not_installed", "agent": agent["agent"]}}
                rejection = "execution_error", None
            else:
                cmd, stdin = _launch_args(opts, agent)
                code, receipt = _call_orca(
                    cmd, input_text=stdin, timeout=opts.timeout + (15 if opts.mode == "worker" else 0),
                )
                if _started(opts.mode, code, receipt):
                    return result | {"started": True, "receipt": receipt}
                rejection = _confirmed_rejection(receipt)

            result["receipt"] = receipt
            if rejection is None:
                return result | {"error": "Orca start was not confirmed. Inspect the receipt before retrying."}
            outcome, retry_after = rejection
            report = {"profile": opts.profile, "provider": provider, "model": candidate["model"], "outcome": outcome}
            if outcome in COOLDOWN_OUTCOMES and retry_after is not None:
                report["retry_after_seconds"] = retry_after
            try:
                _post(client, opts, "/api/report", report)
            except OrcaBridgeError as exc:
                return result | {"error": str(exc)}
            exclude = provider
        return result | {"error": "No further Orca start attempts for this request"}
