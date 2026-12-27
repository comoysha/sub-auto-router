from __future__ import annotations

from sub_auto_router.models import Candidate, PromptDeliveryRule
from sub_auto_router.transports.base import (
    PromptTransport,
    format_stream_json_user_message,
    parse_stream_json_results,
    run_text_subprocess,
)


class PassthroughTransport(PromptTransport):
    """Single-turn prompt delivery transport (plain stdin or single stream-json event)."""

    name = "passthrough"

    def execute(
        self,
        command: list[str],
        candidate: Candidate,
        prompt: str,
        env: dict[str, str],
        timeout: float,
        policy: PromptDeliveryRule,
    ) -> tuple[int, str, str]:
        del policy
        if candidate.provider == "antigravity":
            return _execute_single_stream_json(command, prompt, env, timeout)
        return run_text_subprocess(command, prompt, env, timeout)


def _execute_single_stream_json(
    command: list[str],
    prompt: str,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str, str]:
    rc, stdout, stderr = run_text_subprocess(
        command,
        format_stream_json_user_message(prompt),
        env,
        timeout,
    )
    if rc in (124, 126, 127) and not stdout:
        return rc, "", stderr
    results = parse_stream_json_results(stdout)
    if results:
        final = results[-1]
        if rc == 0 and final.get("status") == "SUCCESS":
            return 0, str(final.get("response") or ""), stderr
        return rc or 1, "", stderr + "\n" + str(final.get("error") or "")
    return rc or 1, "", stderr or "Antigravity did not return a final result"
