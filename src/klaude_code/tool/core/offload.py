"""Tool output offload & head/tail truncation.

- Read handles its own line/char pagination and is passed through untouched.
- All other tools truncate head + tail when exceeding line or char thresholds
  and persist the full output to a session-scoped (or fallback temp) log file.
"""

from __future__ import annotations

import os
import secrets
import shutil
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import Field

from klaude_code.const import (
    TOOL_OUTPUT_DISPLAY_HEAD,
    TOOL_OUTPUT_DISPLAY_HEAD_LINES,
    TOOL_OUTPUT_DISPLAY_TAIL,
    TOOL_OUTPUT_DISPLAY_TAIL_LINES,
    TOOL_OUTPUT_MAX_LENGTH,
    TOOL_OUTPUT_MAX_LINES,
    TOOL_OUTPUT_TRUNCATION_DIR,
    ProjectPaths,
)
from klaude_code.protocol import message, tools

if TYPE_CHECKING:
    from klaude_code.tool.core.context import ToolContext


@dataclass
class OffloadResult:
    """Result of offload/truncation operation."""

    output: str
    was_truncated: bool
    offloaded_path: str | None = None
    original_length: int = 0
    truncated_chars: int = 0


class ToolResultWithOutputPath(message.ToolResultMessage):
    """A tool result whose full output is already stored by the tool."""

    output_path: Path | None = Field(default=None, exclude=True)


def _session_output_dir(context: ToolContext) -> Path | None:
    session_id = context.session_id
    if session_id and Path(session_id).name == session_id and session_id not in {".", ".."}:
        try:
            paths = ProjectPaths.for_work_dir(context.work_dir)
            return paths.session_dir(session_id) / "tool_outputs"
        except (OSError, RuntimeError, ValueError):
            pass
    return None


_OFFLOAD_RETENTION_SECONDS = 7 * 24 * 60 * 60
_LAST_PRUNE_AT: float = 0.0
_PRUNE_INTERVAL_SECONDS = 60 * 60


class HeadTailBuffer:
    """Streaming byte buffer bounded to max_bytes, keeping 50% head and 50% tail."""

    def __init__(self, max_bytes: int = 1024 * 1024) -> None:
        if max_bytes < 0:
            raise ValueError("max_bytes must be non-negative")
        self._max_bytes = max_bytes
        self._head_budget = max_bytes // 2
        self._tail_budget = max_bytes - self._head_budget
        self._head = bytearray()
        self._tail: deque[bytes] = deque()
        self._tail_bytes = 0
        self._omitted_bytes = 0

    @property
    def omitted_bytes(self) -> int:
        return self._omitted_bytes

    def push(self, chunk: bytes) -> None:
        if not chunk:
            return
        if self._max_bytes == 0:
            self._omitted_bytes += len(chunk)
            return

        if len(self._head) < self._head_budget:
            take = min(len(chunk), self._head_budget - len(self._head))
            self._head.extend(chunk[:take])
            chunk = chunk[take:]
            if not chunk:
                return

        if self._tail_budget == 0:
            self._omitted_bytes += len(chunk)
            return

        if len(chunk) >= self._tail_budget:
            self._omitted_bytes += self._tail_bytes + (len(chunk) - self._tail_budget)
            self._tail.clear()
            self._tail.append(chunk[-self._tail_budget :])
            self._tail_bytes = self._tail_budget
            return

        self._tail.append(chunk)
        self._tail_bytes += len(chunk)
        while self._tail_bytes > self._tail_budget and self._tail:
            excess = self._tail_bytes - self._tail_budget
            oldest = self._tail[0]
            if len(oldest) <= excess:
                self._tail.popleft()
                self._tail_bytes -= len(oldest)
                self._omitted_bytes += len(oldest)
            else:
                self._tail[0] = oldest[excess:]
                self._tail_bytes -= excess
                self._omitted_bytes += excess

    @staticmethod
    def _trim_incomplete_utf8_tail(data: bytes) -> tuple[bytes, int]:
        """Trim trailing bytes of an incomplete UTF-8 sequence so head ends on a codepoint boundary."""
        if not data:
            return data, 0
        # Inspect at most the last 3 bytes for an incomplete leading byte.
        n = len(data)
        start = max(0, n - 4)
        for idx in range(n - 1, start - 1, -1):
            b = data[idx]
            if b < 0x80:
                return data, 0
            if (b & 0xC0) != 0x80:
                # Found leading byte; determine expected sequence length.
                expected = 2 if (b & 0xE0) == 0xC0 else 3 if (b & 0xF0) == 0xE0 else 4 if (b & 0xF8) == 0xF0 else 1
                actual = n - idx
                if actual < expected:
                    return data[:idx], actual
                return data, 0
        return data, 0

    @staticmethod
    def _trim_incomplete_utf8_head(data: bytes) -> tuple[bytes, int]:
        """Trim leading UTF-8 continuation bytes so tail begins on a codepoint boundary."""
        trimmed = 0
        while trimmed < len(data) and (data[trimmed] & 0xC0) == 0x80:
            trimmed += 1
        return data[trimmed:], trimmed

    def to_bytes(self) -> bytes:
        tail_bytes = b"".join(self._tail)
        if self._omitted_bytes <= 0:
            return bytes(self._head) + tail_bytes
        head_bytes, head_trim = self._trim_incomplete_utf8_tail(bytes(self._head))
        tail_bytes, tail_trim = self._trim_incomplete_utf8_head(tail_bytes)
        total_omitted = self._omitted_bytes + head_trim + tail_trim
        marker = f"\n... {total_omitted} bytes omitted ...\n".encode("ascii")
        return head_bytes + marker + tail_bytes

    def to_text(self) -> str:
        return self.to_bytes().decode("utf-8", errors="replace")


def prune_stale_offload_files(directory: Path, *, max_age_s: float = _OFFLOAD_RETENTION_SECONDS) -> int:
    """Best-effort removal of expired klaude offload and webfetch artifacts based on mtime."""
    removed = 0
    try:
        if not directory.is_dir():
            return 0
        cutoff = time.time() - max_age_s
        for entry in directory.iterdir():
            name = entry.name
            is_offload_log = name.startswith("klaude-") and entry.suffix == ".log"
            is_webfetch_file = name.startswith("klaude-webfetch-") and entry.suffix in {".txt", ".pdf", ".bin"}
            if not (is_offload_log or is_webfetch_file):
                continue
            try:
                if entry.is_file() and entry.stat().st_mtime < cutoff:
                    entry.unlink()
                    removed += 1
            except OSError:
                continue
    except OSError:
        return removed
    return removed


def _maybe_prune_fallback_dir(directory: Path) -> None:
    global _LAST_PRUNE_AT
    now = time.monotonic()
    if now - _LAST_PRUNE_AT < _PRUNE_INTERVAL_SECONDS:
        return
    _LAST_PRUNE_AT = now
    prune_stale_offload_files(directory)


def _save_to_file(
    output: str,
    tool_name: str | None,
    context: ToolContext | None,
    fallback_dir: Path,
) -> str | None:
    """Save full output to file. Returns path or None on failure."""
    _maybe_prune_fallback_dir(fallback_dir)
    directories = [fallback_dir]
    session_dir = _session_output_dir(context) if context is not None else None
    if session_dir is not None:
        directories.insert(0, session_dir)
    safe_name = (tool_name or "unknown").replace("/", "_").lower()
    filename = f"klaude-{safe_name}-{secrets.token_hex(8)}.log"
    for directory in directories:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            file_path = directory / filename
            file_path.write_text(output, encoding="utf-8")
            return str(file_path)
        except (OSError, ValueError):
            continue
    return None


def preserve_bash_output(output: str, context: ToolContext, log_path: Path | None) -> Path | None:
    """Preserve a foreground log before releasing it to shell retention."""
    if log_path is None or (
        len(output) <= TOOL_OUTPUT_MAX_LENGTH and len(output.splitlines()) <= TOOL_OUTPUT_MAX_LINES
    ):
        return None
    directory = _session_output_dir(context)
    if directory is None:
        return None
    path = directory / f"klaude-bash-{log_path.name}"
    try:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            os.link(log_path, path)
        except OSError:
            shutil.copyfile(log_path, path)
    except (OSError, ValueError):
        return None
    return path


def _format_truncation_header(unit: str, head: int, tail: int, total: int, offloaded_path: str | None) -> str:
    if offloaded_path:
        return (
            f"<system-reminder>Output truncated due to length. "
            f"Showing first {head} and last {tail} {unit} of {total} {unit}. "
            f"Use Read (with offset/limit) or rg to inspect specific sections. "
            f"Full output saved to: {offloaded_path} </system-reminder>\n\n"
        )
    return (
        f"<system-reminder>Output truncated due to length. "
        f"Showing first {head} and last {tail} {unit} of {total} {unit}."
        f"</system-reminder>\n\n"
    )


def offload_tool_output(
    output: str,
    tool_name: str | None = None,
    *,
    context: ToolContext | None = None,
    existing_output_path: Path | None = None,
    max_length: int = TOOL_OUTPUT_MAX_LENGTH,
    head_chars: int = TOOL_OUTPUT_DISPLAY_HEAD,
    tail_chars: int = TOOL_OUTPUT_DISPLAY_TAIL,
    max_lines: int = TOOL_OUTPUT_MAX_LINES,
    head_lines: int = TOOL_OUTPUT_DISPLAY_HEAD_LINES,
    tail_lines: int = TOOL_OUTPUT_DISPLAY_TAIL_LINES,
    offload_dir: str | Path | None = None,
    save_to_file: bool = True,
) -> OffloadResult:
    """Truncate and optionally offload oversized tool output."""
    original_length = len(output)
    if tool_name == tools.READ:
        return OffloadResult(output=output, was_truncated=False, original_length=original_length)

    lines = output.splitlines()
    total_lines = len(lines)
    needs_char_truncation = original_length > max_length
    needs_line_truncation = total_lines > max_lines
    if not (needs_char_truncation or needs_line_truncation):
        return OffloadResult(output=output, was_truncated=False, original_length=original_length)

    offloaded_path: str | None = None
    if save_to_file:
        if existing_output_path is not None:
            try:
                if existing_output_path.is_file():
                    offloaded_path = str(existing_output_path)
            except OSError:
                pass
        if offloaded_path is None:
            offloaded_path = _save_to_file(
                output,
                tool_name,
                context,
                Path(offload_dir) if offload_dir is not None else Path(TOOL_OUTPUT_TRUNCATION_DIR),
            )

    if needs_char_truncation:
        hidden = original_length - head_chars - tail_chars
        header = _format_truncation_header("chars", head_chars, tail_chars, original_length, offloaded_path)
        truncated_output = f"{header}{output[:head_chars]}\n\n<...{hidden} chars omitted...>\n\n{output[-tail_chars:]}"
    else:
        hidden = total_lines - head_lines - tail_lines
        header = _format_truncation_header("lines", head_lines, tail_lines, total_lines, offloaded_path)
        head = "\n".join(lines[:head_lines])
        tail = "\n".join(lines[-tail_lines:])
        truncated_output = f"{header}{head}\n\n<...{hidden} lines omitted...>\n\n{tail}"

    return OffloadResult(
        output=truncated_output,
        was_truncated=True,
        offloaded_path=offloaded_path,
        original_length=original_length,
        truncated_chars=hidden,
    )
