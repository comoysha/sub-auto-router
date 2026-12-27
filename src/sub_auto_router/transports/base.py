from __future__ import annotations

import codecs
import json
import subprocess
from abc import ABC, abstractmethod
from typing import Any

from sub_auto_router.models import Candidate, PromptDeliveryRule


class PromptTransport(ABC):
    """Pluggable prompt delivery strategy for headless CLI invocations."""

    name: str = ""

    @abstractmethod
    def execute(
        self,
        command: list[str],
        candidate: Candidate,
        prompt: str,
        env: dict[str, str],
        timeout: float,
        policy: PromptDeliveryRule,
    ) -> tuple[int, str, str]:
        """Deliver prompt to command and return (returncode, stdout, stderr)."""


def split_text_by_bytes(
    text: str,
    max_bytes: int,
    encoding: str = "utf-8",
) -> list[str]:
    """Split text losslessly into chunks whose encoded length is <= max_bytes.

    Prefers newline boundaries and falls back to whole Unicode characters when a
    single line exceeds max_bytes.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
        raise ValueError(f"max_bytes must be a positive integer, got {max_bytes!r}")
    codecs.lookup(encoding)
    if not text:
        return [""]

    chunks: list[str] = []
    current_parts: list[str] = []
    current_bytes = 0

    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode(encoding))
        if line_bytes <= max_bytes:
            if current_parts and current_bytes + line_bytes > max_bytes:
                chunks.append("".join(current_parts))
                current_parts = [line]
                current_bytes = line_bytes
            else:
                current_parts.append(line)
                current_bytes += line_bytes
            continue

        if current_parts:
            chunks.append("".join(current_parts))
            current_parts = []
            current_bytes = 0

        piece_parts: list[str] = []
        piece_bytes = 0
        for ch in line:
            ch_bytes = len(ch.encode(encoding))
            if ch_bytes > max_bytes:
                raise ValueError(
                    f"Single character requires {ch_bytes} bytes in {encoding!r}, "
                    f"exceeding max_bytes={max_bytes}"
                )
            if piece_parts and piece_bytes + ch_bytes > max_bytes:
                chunks.append("".join(piece_parts))
                piece_parts = [ch]
                piece_bytes = ch_bytes
            else:
                piece_parts.append(ch)
                piece_bytes += ch_bytes
        if piece_parts:
            chunks.append("".join(piece_parts))

    if current_parts:
        chunks.append("".join(current_parts))

    return chunks


def run_text_subprocess(
    command: list[str],
    stdin_text: str,
    env: dict[str, str],
    timeout: float,
) -> tuple[int, str, str]:
    """Run a CLI subprocess with UTF-8 stdin and standardized timeout/OS exit codes."""
    try:
        proc = subprocess.run(
            command,
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            check=False,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Provider execution timed out after {timeout:g} seconds"
    except OSError as exc:
        return (127 if isinstance(exc, FileNotFoundError) else 126), "", str(exc)


def format_stream_json_user_message(text: str) -> str:
    """Encode a single stream-json NDJSON user message line."""
    payload = {"event": "user", "message": {"content": [{"type": "text", "text": text}]}}
    return json.dumps(payload, ensure_ascii=False) + "\n"


def parse_stream_json_results(stdout: str) -> list[dict[str, Any]]:
    """Extract all `event == 'result'` result payloads from stream-json stdout."""
    results: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("event") == "result":
            result = event.get("result")
            if isinstance(result, dict):
                results.append(result)
    return results
