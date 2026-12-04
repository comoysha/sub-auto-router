from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
from typing import Mapping

from sub_auto_router.models import Candidate, RouterConfig
from sub_auto_router.providers.base import BaseProvider

# Preserve normal local CLI login and configuration paths. Strip inherited
# credentials and backend overrides that could select metered API access.
_ENV_PREFIXES = (
    "OPENAI_", "AZURE_OPENAI_", "ANTHROPIC_", "CLAUDE_CODE_OAUTH_", "KIMI_API_",
    "MOONSHOT_", "XAI_", "GROK_API_", "GEMINI_", "GOOGLE_GENAI_", "CODEX_API_",
    "AGY_API_", "ANTIGRAVITY_API_",
)
_ENV_DROP = {
    "CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SKIP_AUTH_LOGIN", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
    "KIMI_BASE_URL", "KIMI_API_KEY", "KIMI_API_BASE", "KIMI_CODE_API_KEY",
    "KIMI_CODE_API_BASE", "KIMI_CODE_BASE_URL", "KIMI_CODE_API_TOKEN",
    "GROK_WS_URL", "GROK_WS_ORIGIN", "GROK_AUTH_TOKEN", "GROK_API_KEY",
    "GOOGLE_API_KEY", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_CLOUD_ACCESS_TOKEN",
    "ANTIGRAVITY_API_KEY", "AGY_API_KEY", "AGY_ACCESS_TOKEN", "ANTIGRAVITY_ACCESS_TOKEN",
    "SUB_ROUTER_TOKEN", "FEISHU_NOTIFY_WEBHOOK",
}


def subscription_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    env = os.environ if source is None else source
    result = {
        key: value for key, value in env.items()
        if key not in _ENV_DROP and not key.startswith(_ENV_PREFIXES)
    }
    result["TZ"] = "Asia/Shanghai"
    return result


def build_headless_command(adapter: BaseProvider, candidate: Candidate, config: RouterConfig) -> list[str]:
    binary, *args = adapter.build_command(candidate, (), config=config)
    if candidate.provider == "codex":
        return [binary, "exec", "--ephemeral", "--skip-git-repo-check", *args, "-"]
    if candidate.provider == "claude":
        return [binary, *args, "--print", "--no-session-persistence", "--output-format", "text"]
    if candidate.provider == "kimi":
        if candidate.extra_args:
            raise ValueError("Kimi ACP headless execution does not support extra_args")
        return [binary, "acp"]
    if candidate.provider == "grok":
        return [binary, *args, "--output-format", "plain", "--prompt-file", "/dev/stdin"]
    if candidate.provider == "antigravity":
        return [
            binary, *args, "--input-format", "stream-json", "--output-format", "stream-json",
            "--disable-slash-commands",
        ]
    raise ValueError(f"Headless execution is unavailable for '{candidate.provider}'")


def execute_prompt(
    command: list[str], candidate: Candidate, prompt: str, *, timeout: float = 300,
) -> tuple[int, str, str]:
    env = subscription_env()
    try:
        if candidate.provider == "kimi":
            return _execute_kimi(command, candidate, prompt, env, timeout)
        if candidate.provider == "antigravity":
            return _execute_antigravity(command, prompt, env, timeout)
        result = _run(command, prompt, env, timeout)
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Provider execution timed out after {timeout:g} seconds"
    except OSError as exc:
        return (127 if isinstance(exc, FileNotFoundError) else 126), "", str(exc)


def _run(
    command: list[str], prompt: str, env: dict[str, str], timeout: float,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command, input=prompt, capture_output=True, text=True,
        encoding="utf-8", errors="replace", env=env, check=False, timeout=timeout,
    )


def _execute_antigravity(
    command: list[str], prompt: str, env: dict[str, str], timeout: float,
) -> tuple[int, str, str]:
    message = {"event": "user", "message": {"content": [{"type": "text", "text": prompt}]}}
    result = _run(command, json.dumps(message, ensure_ascii=False) + "\n", env, timeout)
    final = None
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            final = event.get("result")
    if isinstance(final, dict):
        if result.returncode == 0 and final.get("status") == "SUCCESS":
            return 0, str(final.get("response") or ""), result.stderr
        return result.returncode or 1, "", result.stderr + "\n" + str(final.get("error") or "")
    return result.returncode or 1, "", result.stderr or "Antigravity did not return a final result"


class _ACPError(Exception):
    pass


class _KimiSession:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process
        self.request_id = 0
        self.chunks: list[str] = []

    def send(self, message: dict) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def request(self, method: str, params: dict) -> dict:
        assert self.process.stdout is not None
        self.request_id += 1
        self.send({"id": self.request_id, "method": method, "params": params})
        for line in self.process.stdout:
            try:
                message = json.loads(line)
            except ValueError as exc:
                raise _ACPError("Invalid Kimi ACP response") from exc
            if not isinstance(message, dict):
                raise _ACPError("Invalid Kimi ACP response")
            if message.get("method") == "session/update":
                update = message.get("params", {}).get("update", {})
                if update.get("sessionUpdate") == "agent_message_chunk":
                    content = update.get("content", {})
                    if content.get("type") == "text":
                        self.chunks.append(content["text"])
            elif "method" in message and "id" in message:
                reply = (
                    {"result": {"outcome": {"outcome": "cancelled"}}}
                    if message["method"] == "session/request_permission"
                    else {"error": {"code": -32601, "message": "Unsupported client method"}}
                )
                self.send({"id": message["id"], **reply})
            elif message.get("id") == self.request_id:
                if "error" in message:
                    error = message["error"]
                    raise _ACPError(f'{error.get("code", "")} {error.get("message", "Kimi ACP failed")}')
                result = message.get("result")
                if isinstance(result, dict):
                    return result
                raise _ACPError("Invalid Kimi ACP result")
        raise _ACPError("Kimi ACP closed before replying")

    def run(self, candidate: Candidate, prompt: str) -> None:
        self.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        session = self.request("session/new", {"cwd": os.getcwd(), "mcpServers": []})
        scope = {"sessionId": session["sessionId"]}
        options = {option["id"]: option.get("currentValue") for option in session.get("configOptions") or []}
        if "model" in options:
            if options["model"] != candidate.model:
                self.request("session/set_config_option", {**scope, "configId": "model", "value": candidate.model})
        else:
            self.request("session/set_model", {**scope, "modelId": candidate.model})
        if candidate.reasoning_effort and "thinking" in options:
            if options["thinking"] != candidate.reasoning_effort:
                self.request("session/set_config_option", {
                    **scope, "configId": "thinking", "value": candidate.reasoning_effort,
                })
        result = self.request("session/prompt", {**scope, "prompt": [{"type": "text", "text": prompt}]})
        if result.get("stopReason") != "end_turn":
            raise _ACPError(f'Kimi stopped with {result.get("stopReason") or "an unknown result"}')


def _execute_kimi(
    command: list[str], candidate: Candidate, prompt: str, env: dict[str, str], timeout: float,
) -> tuple[int, str, str]:
    with tempfile.TemporaryFile() as diagnostics:
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=diagnostics,
            env=env, text=True, encoding="utf-8", errors="replace",
        ) as process:
            session = _KimiSession(process)
            error = ""
            expired = threading.Event()

            def stop_on_timeout() -> None:
                expired.set()
                process.kill()

            timer = threading.Timer(timeout, stop_on_timeout)
            timer.start()
            try:
                session.run(candidate, prompt)
            except (_ACPError, BrokenPipeError, KeyError, TypeError) as exc:
                error = str(exc)
            finally:
                assert process.stdin is not None
                try:
                    process.stdin.close()
                except BrokenPipeError:
                    pass
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                finally:
                    timer.cancel()
            if expired.is_set():
                return 124, "", f"Provider execution timed out after {timeout:g} seconds"
        diagnostics.seek(0, os.SEEK_END)
        diagnostics.seek(max(0, diagnostics.tell() - 16_384))
        stderr = diagnostics.read().decode("utf-8", errors="replace")
        if error or process.returncode:
            return process.returncode or 1, "", f"{error}\n{stderr}".strip()
        return 0, "".join(session.chunks), ""
