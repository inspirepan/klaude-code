"""Shared primitives for ReadTool and its per-format handlers.

Holds the segment-reading dataclasses, line numbering, file-access tracking and
small helpers used by both the tool dispatch (read_tool.py) and the format
handlers (read_handlers.py). Kept separate to avoid a circular import.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from klaude_code.const import (
    READ_CHAR_LIMIT_PER_LINE,
    READ_GLOBAL_LINE_CAP,
    READ_MAX_CHARS,
    ProjectPaths,
    project_key_from_path,
)
from klaude_code.protocol.models import FileStatus
from klaude_code.tool.core.context import FileTracker, ToolContext
from klaude_code.tool.file._utils import file_exists, is_directory, open_text

_IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _format_numbered_line(line_no: int, content: str) -> str:
    # 6-width right-aligned line number followed by a right arrow
    return f"{line_no:>6}→{content}"


@dataclass
class ReadOptions:
    file_path: str
    offset: int
    limit: int | None
    char_limit_per_line: int | None = READ_CHAR_LIMIT_PER_LINE
    global_line_cap: int | None = READ_GLOBAL_LINE_CAP
    max_total_chars: int | None = READ_MAX_CHARS


@dataclass
class ReadSegmentResult:
    total_lines: int
    selected_lines: list[tuple[int, str]]
    remaining_selected_beyond_cap: int
    remaining_due_to_char_limit: int
    next_offset: int | None
    content_sha256: str
    cached_content: str | None
    read_complete: bool
    stat: os.stat_result


def _read_segment(options: ReadOptions) -> ReadSegmentResult:
    total_lines = 0
    selected_lines: list[tuple[int, str]] = []
    snapshot_lines: list[str] = []
    selected_chars = 0
    char_limit_reached = line_truncated = False
    hasher = hashlib.sha256()
    bounds = [limit for limit in (options.limit, options.global_line_cap) if limit is not None]
    window = range(min(bounds)) if bounds else count()

    with open_text(options.file_path) as f:
        stat = os.fstat(f.fileno())
        for _, raw_line in zip(range(options.offset - 1), f, strict=False):
            total_lines += 1
            hasher.update(raw_line.encode("utf-8"))
        for _, raw_line in zip(window, f, strict=False):
            total_lines += 1
            hasher.update(raw_line.encode("utf-8"))
            content = raw_line.removesuffix("\n")
            if total_lines == 1:
                content = content.removeprefix("\ufeff")
            char_limit = options.char_limit_per_line
            if not selected_lines and options.max_total_chars is not None:
                # Always make progress, even when one line exceeds the page budget.
                first_line_limit = max(0, options.max_total_chars - 1)
                char_limit = first_line_limit if char_limit is None else min(char_limit, first_line_limit)
            truncated = char_limit is not None and len(content) > char_limit
            if truncated and char_limit is not None:
                truncated_chars = len(content) - char_limit
                content = content[:char_limit] + f" … (more {truncated_chars} characters in this line are truncated)"
            line_chars = len(content) + 1
            if (
                selected_lines
                and options.max_total_chars is not None
                and selected_chars + line_chars > options.max_total_chars
            ):
                char_limit_reached = True
                break
            selected_lines.append((total_lines, content))
            selected_chars += line_chars
            line_truncated |= truncated
            if options.offset == 1 and options.limit is None:
                newline = "\n" if raw_line.endswith("\n") else ""
                snapshot_lines.append(content + newline)

        # The trailing content only contributes to the hash and line count.
        last_chunk_terminated = True
        while chunk := f.read(64 * 1024):
            hasher.update(chunk.encode("utf-8"))
            total_lines += chunk.count("\n")
            last_chunk_terminated = chunk.endswith("\n")
        total_lines += not last_chunk_terminated

    next_line = options.offset + len(selected_lines)
    remaining = max(0, total_lines - next_line + 1)
    remaining_in_window = remaining if options.limit is None else min(remaining, options.limit - len(selected_lines))
    covers_file = options.offset == 1 and options.limit is None and not remaining

    return ReadSegmentResult(
        total_lines=total_lines,
        selected_lines=selected_lines,
        remaining_selected_beyond_cap=remaining_in_window if not char_limit_reached else 0,
        remaining_due_to_char_limit=remaining_in_window if char_limit_reached else 0,
        next_offset=next_line if remaining else None,
        content_sha256=hasher.hexdigest(),
        cached_content="".join(snapshot_lines) if covers_file else None,
        read_complete=covers_file and not line_truncated,
        stat=stat,
    )


def hash_file_content_sha256(file_path: str) -> str | None:
    """Hash text as Read decodes it, and images as raw bytes."""
    try:
        if _is_supported_image_file(file_path):
            with open(file_path, "rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()

        hasher = hashlib.sha256()
        with open_text(file_path) as f:
            while chunk := f.read(64 * 1024):
                hasher.update(chunk.encode("utf-8"))
        return hasher.hexdigest()
    except OSError:
        return None


def _track_file_access(
    file_tracker: FileTracker | None,
    file_path: str,
    *,
    content_sha256: str | None = None,
    cached_content: str | None = None,
    is_memory: bool = False,
    is_skill: bool = False,
    read_complete: bool = False,
    stat: os.stat_result | None = None,
) -> None:
    if file_tracker is None or not file_exists(file_path) or is_directory(file_path):
        return
    with contextlib.suppress(Exception):
        existing = file_tracker.get(file_path)
        is_mem = is_memory or (existing.is_memory if existing else False)
        is_skill_file = is_skill or (existing.is_skill if existing else False)
        is_dir = existing.is_directory if existing else False
        stat = stat if stat is not None else Path(file_path).stat()
        file_tracker[file_path] = FileStatus(
            mtime=stat.st_mtime,
            mtime_ns=stat.st_mtime_ns,
            ctime_ns=stat.st_ctime_ns,
            size=stat.st_size,
            content_sha256=content_sha256,
            cached_content=cached_content,
            is_memory=is_mem,
            is_skill=is_skill_file,
            skill_attachment_source=None,
            is_directory=is_dir,
            read_complete=read_complete,
        )


def _is_supported_image_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() in _IMAGE_MIME_TYPES


def _image_mime_type(file_path: str) -> str:
    suffix = Path(file_path).suffix.lower()
    mime_type = _IMAGE_MIME_TYPES.get(suffix)
    if mime_type is None:
        raise ValueError(f"Unsupported image file extension: {suffix}")
    return mime_type


def _session_images_dir(context: ToolContext) -> Path:
    images_dir = ProjectPaths(project_key=project_key_from_path(context.work_dir)).images_dir(context.session_id)
    images_dir.mkdir(parents=True, exist_ok=True)
    return images_dir


def _truncate_content(content: str, max_chars: int | None) -> tuple[str, bool]:
    """Truncate content to max_chars, returning (content, was_truncated)."""
    if max_chars is None or len(content) <= max_chars:
        return content, False
    return content[:max_chars], True
