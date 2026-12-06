"""Tool output offload & head/tail truncation.

- Read handles its own line/char pagination and is passed through untouched.
- All other tools truncate head + tail when exceeding line or char thresholds
  and persist the full output to a session-scoped (or fallback temp) log file.
"""

from __future__ import annotations

import os
import secrets
import shutil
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


def _save_to_file(
    output: str,
    tool_name: str | None,
    context: ToolContext | None,
    fallback_dir: Path,
) -> str | None:
    """Save full output to file. Returns path or None on failure."""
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
