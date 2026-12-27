from __future__ import annotations

import fnmatch

from sub_auto_router.models import Candidate, PromptDeliveryRule
from sub_auto_router.transports.base import (
    PromptTransport,
    format_stream_json_user_message,
    parse_stream_json_results,
    run_text_subprocess,
    split_text_by_bytes,
)


def _intermediate_header(index: int, total: int) -> str:
    return (
        f"[PART {index}/{total}] "
        "Store the text below verbatim for a multi-part prompt. "
        "Do not answer, analyze, or run tools yet. Reply only: OK\n\n"
    )


def _final_header(index: int, total: int) -> str:
    return (
        f"[PART {index}/{total} - FINAL] "
        f"Concatenate parts 1 through {total} in order (header lines excluded) "
        "as one single prompt, and output only the final response requested by that prompt.\n\n"
    )


def _header_max_bytes(total_estimate: int, encoding: str) -> int:
    digits = max(1, len(str(max(1, total_estimate))))
    worst = int("9" * digits)
    return max(
        len(_intermediate_header(worst, worst).encode(encoding)),
        len(_final_header(worst, worst).encode(encoding)),
    )


def build_chunk_messages(
    prompt: str,
    *,
    chunk_bytes: int,
    encoding: str = "utf-8",
) -> list[str]:
    """Split prompt into protocol-wrapped messages each <= chunk_bytes encoded."""
    if isinstance(chunk_bytes, bool) or not isinstance(chunk_bytes, int) or chunk_bytes <= 0:
        raise ValueError(f"chunk_bytes must be a positive integer, got {chunk_bytes!r}")

    prompt_bytes = len(prompt.encode(encoding))
    total_estimate = max(2, (prompt_bytes + chunk_bytes - 1) // chunk_bytes)
    for _ in range(8):
        reserve = _header_max_bytes(total_estimate, encoding)
        body_budget = chunk_bytes - reserve
        if body_budget <= 0:
            raise ValueError(
                f"chunk_bytes={chunk_bytes} is too small for protocol header "
                f"({reserve} bytes in {encoding!r})"
            )
        raw_chunks = split_text_by_bytes(prompt, body_budget, encoding=encoding)
        actual_total = len(raw_chunks)
        if actual_total <= 1:
            return [prompt]
        messages = [
            (
                _final_header(idx, actual_total) + chunk
                if idx == actual_total
                else _intermediate_header(idx, actual_total) + chunk
            )
            for idx, chunk in enumerate(raw_chunks, start=1)
        ]
        if all(len(msg.encode(encoding)) <= chunk_bytes for msg in messages):
            return messages
        total_estimate = max(actual_total, total_estimate * 10)

    raise ValueError(
        f"Unable to fit chunked messages within chunk_bytes={chunk_bytes} ({encoding!r})"
    )


class StreamJsonChunkedTransport(PromptTransport):
    """Deliver oversized prompts as multi-turn NDJSON user events in one CLI process."""

    name = "stream_json_chunked"

    def execute(
        self,
        command: list[str],
        candidate: Candidate,
        prompt: str,
        env: dict[str, str],
        timeout: float,
        policy: PromptDeliveryRule,
    ) -> tuple[int, str, str]:
        encoding = policy.encoding or "utf-8"
        max_input_bytes = policy.max_input_bytes
        model_matches = any(fnmatch.fnmatchcase(candidate.model, pat) for pat in policy.models)
        should_chunk = (
            policy.enabled
            and model_matches
            and max_input_bytes is not None
            and len(prompt.encode(encoding)) > max_input_bytes
        )

        if not should_chunk:
            messages = [prompt]
        else:
            assert max_input_bytes is not None
            effective_chunk_bytes = (
                policy.chunk_bytes if policy.chunk_bytes is not None else max_input_bytes
            )
            messages = build_chunk_messages(
                prompt,
                chunk_bytes=effective_chunk_bytes,
                encoding=encoding,
            )

        payload = "".join(format_stream_json_user_message(msg) for msg in messages)
        rc, stdout, stderr = run_text_subprocess(command, payload, env, timeout)
        if rc in (124, 126, 127) and not stdout:
            return rc, "", stderr

        results = parse_stream_json_results(stdout)
        expected_turns = len(messages)
        if expected_turns == 1:
            if results:
                final = results[-1]
                if rc == 0 and final.get("status") == "SUCCESS":
                    return 0, str(final.get("response") or ""), stderr
                return rc or 1, "", stderr + "\n" + str(final.get("error") or "")
            return rc or 1, "", stderr or "Provider did not return a final result"

        for idx, result in enumerate(results, start=1):
            if result.get("status") != "SUCCESS":
                err = str(result.get("error") or f"status={result.get('status')!r}")
                detail = f"Chunk {idx}/{expected_turns} failed: {err}"
                if stderr:
                    detail = f"{stderr}\n{detail}"
                return rc or 1, "", detail

        if len(results) < expected_turns:
            detail = (
                f"Stream-json chunked delivery received {len(results)}/{expected_turns} "
                "result events"
            )
            if stderr:
                detail = f"{stderr}\n{detail}"
            return rc or 1, "", detail

        if rc != 0:
            return rc, "", stderr or f"Provider exited with code {rc}"

        return 0, str(results[-1].get("response") or ""), stderr
