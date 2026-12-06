"""Per-format read handlers for ReadTool.

Each handler reads one file format (text/PDF/notebook/image) and returns a
ToolResultMessage. ReadTool delegates to these so format-specific logic stays
cohesive and isolated from the tool's dispatch/validation code.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from pathlib import Path

from klaude_code.const import (
    READ_CHAR_LIMIT_PER_LINE,
    READ_GLOBAL_LINE_CAP,
    READ_MAX_CHARS,
    READ_MAX_IMAGE_BYTES,
    READ_PARTIAL_PREVIEW_MAX_LINES,
)
from klaude_code.llm.image import detect_mime_type_from_bytes, freeze_image_to_file_for_history, validate_image_bytes
from klaude_code.protocol import message
from klaude_code.protocol.models import ImageUIExtra, ReadPreviewLine, ReadPreviewUIExtra
from klaude_code.tool.core.context import ToolContext
from klaude_code.tool.file.fs import image_mime_type, open_text, session_images_dir, track_file_access


def _format_numbered_line(line_no: int, content: str) -> str:
    # 6-width right-aligned line number followed by a right arrow
    return f"{line_no:>6}→{content}"


def _truncate_content(content: str, max_chars: int | None) -> tuple[str, bool]:
    """Truncate content to max_chars, returning (content, was_truncated)."""
    if max_chars is None or len(content) <= max_chars:
        return content, False
    return content[:max_chars], True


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
    read_complete: bool
    stat: os.stat_result


def _read_segment(options: ReadOptions) -> ReadSegmentResult:
    total_lines = 0
    selected_lines: list[tuple[int, str]] = []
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
        read_complete=covers_file and not line_truncated,
        stat=stat,
    )


async def read_image(
    file_path: str,
    size_bytes: int,
    context: ToolContext,
) -> message.ToolResultMessage:
    """Read a supported image file and snapshot it into session history."""
    if size_bytes > READ_MAX_IMAGE_BYTES:
        size_mb = size_bytes / (1024 * 1024)
        limit_mb = READ_MAX_IMAGE_BYTES / (1024 * 1024)
        return message.ToolResultMessage(
            status="error",
            output_text=(
                f"<tool_use_error>Image size ({size_mb:.2f}MB) exceeds maximum supported size ({limit_mb:.2f}MB) for inline transfer.</tool_use_error>"
            ),
        )
    try:
        mime_type = image_mime_type(file_path)
        with open(file_path, "rb") as image_file:
            image_bytes = image_file.read()
        await asyncio.to_thread(validate_image_bytes, image_bytes)
        # Correct MIME type if magic bytes disagree with extension
        detected = detect_mime_type_from_bytes(image_bytes)
        if detected:
            mime_type = detected
        # Snapshot compression is ~1s of CPU for a multi-MB image; run it in a
        # thread so the event loop (display, spinner, LLM stream) keeps moving.
        image_part = await asyncio.to_thread(
            freeze_image_to_file_for_history,
            message.ImageFilePart(file_path=file_path, mime_type=mime_type),
            images_dir=session_images_dir(context),
        )
        if image_part is None:
            raise OSError("failed to snapshot image for session history")
    except Exception as exc:
        return message.ToolResultMessage(
            status="error",
            output_text=f"<tool_use_error>Failed to read image file: {exc}</tool_use_error>",
        )

    track_file_access(
        context.file_tracker, file_path, content_sha256=hashlib.sha256(image_bytes).hexdigest(), read_complete=True
    )
    size_kb = size_bytes / 1024.0 if size_bytes else 0.0
    output_text = f"[image] {Path(file_path).name} ({size_kb:.1f}KB)"
    scale_hint = _format_image_scale_hint(image_bytes, image_part.file_path)
    if scale_hint:
        output_text = f"{output_text}\n{scale_hint}"
    return message.ToolResultMessage(
        status="success",
        output_text=output_text,
        parts=[image_part],
        ui_extra=ImageUIExtra(file_path=image_part.file_path),
    )


def _format_image_scale_hint(original_bytes: bytes, snapshot_path: str) -> str | None:
    """Return a coordinate scaling note when the snapshot was downscaled from the original image."""
    try:
        from io import BytesIO

        from PIL import Image

        with Image.open(BytesIO(original_bytes)) as orig_img:
            orig_w, orig_h = orig_img.size
        with Image.open(snapshot_path) as disp_img:
            disp_w, disp_h = disp_img.size
    except Exception:
        return None
    if disp_w <= 0 or disp_h <= 0:
        return None
    if orig_w > disp_w or orig_h > disp_h:
        scale_x = orig_w / disp_w
        scale_y = orig_h / disp_h
        scale = max(scale_x, scale_y)
        return (
            f"[Image: original {orig_w}x{orig_h}, displayed at {disp_w}x{disp_h}. "
            f"Multiply coordinates by {scale:.2f} to map to original image.]"
        )
    return None


async def read_pdf(
    file_path: str,
    context: ToolContext,
    max_chars: int | None,
) -> message.ToolResultMessage:
    """Read a PDF using pdfplumber if available, otherwise return a helpful error."""
    try:
        import pdfplumber  # type: ignore[import-untyped]  # ty: ignore[unresolved-import]  # optional dependency
    except ImportError:
        return message.ToolResultMessage(
            status="error",
            output_text=(
                "<tool_use_error>PDF files require pdfplumber. Install with: uv add pdfplumber\n"
                "Or use a Python script:\n\n"
                "```python\n"
                "# /// script\n"
                '# dependencies = ["pdfplumber"]\n'
                "# ///\n"
                "import pdfplumber\n\n"
                f"with pdfplumber.open('{file_path}') as pdf:\n"
                "    for page in pdf.pages:\n"
                "        print(page.extract_text())\n"
                "```\n"
                "</tool_use_error>"
            ),
        )

    def _extract() -> str:
        pages_text: list[str] = []
        with pdfplumber.open(file_path) as pdf:  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
            for i, page in enumerate(pdf.pages, 1):  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType,reportUnknownArgumentType]
                text: str = page.extract_text() or ""  # pyright: ignore[reportUnknownMemberType,reportUnknownVariableType]
                pages_text.append(f"--- Page {i} ---\n{text}")
        return "\n\n".join(pages_text)

    try:
        content = await asyncio.to_thread(_extract)
    except Exception as exc:
        return message.ToolResultMessage(
            status="error",
            output_text=f"<tool_use_error>Failed to read PDF: {exc}</tool_use_error>",
        )

    content, truncated = _truncate_content(content, max_chars)

    track_file_access(context.file_tracker, file_path)
    header = f"[PDF] {Path(file_path).name}"
    suffix = "\n\n... (content truncated due to size limit)" if truncated else ""
    return message.ToolResultMessage(
        status="success",
        output_text=f"{header}\n\n{content}{suffix}",
    )


async def read_notebook(
    file_path: str,
    context: ToolContext,
    max_chars: int | None,
) -> message.ToolResultMessage:
    """Read a Jupyter notebook (.ipynb) and return cells as structured text."""

    def _parse() -> str:
        with open(file_path, encoding="utf-8") as f:
            nb = json.load(f)
        cells = nb.get("cells", [])
        parts: list[str] = []
        for i, cell in enumerate(cells, 1):
            cell_type = cell.get("cell_type", "unknown")
            source = "".join(cell.get("source", []))
            header = f"--- Cell {i} [{cell_type}] ---"
            parts.append(f"{header}\n{source}")
            # Include text outputs for code cells
            outputs = cell.get("outputs", [])
            for output in outputs:
                if "text" in output:
                    text = "".join(output["text"])
                    parts.append(f"[output]\n{text}")
                elif "data" in output and "text/plain" in output["data"]:
                    text = "".join(output["data"]["text/plain"])
                    parts.append(f"[output]\n{text}")
        return "\n\n".join(parts)

    try:
        content = await asyncio.to_thread(_parse)
    except Exception as exc:
        return message.ToolResultMessage(
            status="error",
            output_text=f"<tool_use_error>Failed to read notebook: {exc}</tool_use_error>",
        )

    content, truncated = _truncate_content(content, max_chars)

    track_file_access(context.file_tracker, file_path)
    header = f"[Notebook] {Path(file_path).name}"
    suffix = "\n\n... (content truncated due to size limit)" if truncated else ""
    return message.ToolResultMessage(
        status="success",
        output_text=f"{header}\n\n{content}{suffix}",
    )


def _render_segment(
    read_result: ReadSegmentResult,
    *,
    line_cap: int | None,
    max_chars: int | None,
) -> str:
    """Render selected lines plus any truncation footer into the output text."""
    lines_out: list[str] = [_format_numbered_line(no, content) for no, content in read_result.selected_lines]

    next_offset = read_result.next_offset
    if read_result.remaining_due_to_char_limit > 0:
        lines_out.append(
            f"… ({read_result.remaining_due_to_char_limit} more lines truncated due to {max_chars} char limit, "
            f"file has {read_result.total_lines} lines total, use offset/limit to read other parts, "
            f"next_offset={next_offset})"
        )
    elif read_result.remaining_selected_beyond_cap > 0:
        lines_out.append(
            f"… ({read_result.remaining_selected_beyond_cap} more lines truncated due to {line_cap} line limit, "
            f"file has {read_result.total_lines} lines total, use offset/limit to read other parts, "
            f"next_offset={next_offset})"
        )
    elif next_offset is not None:
        lines_out.append(f"… (file has {read_result.total_lines} lines total, next_offset={next_offset})")

    return "\n".join(lines_out)


def _build_preview(read_result: ReadSegmentResult, offset: int) -> ReadPreviewUIExtra | None:
    """When reading from the middle of a file, keep the UI preview compact."""
    if offset <= 1:
        return None
    preview_count = READ_PARTIAL_PREVIEW_MAX_LINES
    preview_lines = [
        ReadPreviewLine(line_no=line_no, content=content)
        for line_no, content in read_result.selected_lines[:preview_count]
    ]
    remaining = len(read_result.selected_lines) - len(preview_lines)
    return ReadPreviewUIExtra(lines=preview_lines, remaining_lines=remaining)


async def read_text_file(
    file_path: str,
    context: ToolContext,
    *,
    offset: int,
    limit: int | None,
    char_per_line: int | None,
    line_cap: int | None,
    max_chars: int | None,
    missing_file_error: Callable[[str], str],
) -> message.ToolResultMessage:
    """Read a text file segment, render it and track access.

    Dedup and pre-checks remain in ReadTool; this handler owns the actual
    segment read, rendering and tracking once the file is known to
    be a readable text file.
    """
    try:
        read_result = await asyncio.to_thread(
            _read_segment,
            ReadOptions(
                file_path=file_path,
                offset=offset,
                limit=limit,
                char_limit_per_line=char_per_line,
                global_line_cap=line_cap,
                max_total_chars=max_chars,
            ),
        )
    except FileNotFoundError:
        return message.ToolResultMessage(
            status="error",
            output_text=missing_file_error(file_path),
        )
    except IsADirectoryError:
        return message.ToolResultMessage(
            status="error",
            output_text="<tool_use_error>Illegal operation on a directory: read</tool_use_error>",
        )

    track_file_access(
        context.file_tracker,
        file_path,
        content_sha256=read_result.content_sha256,
        read_complete=read_result.read_complete,
        stat=read_result.stat,
    )
    if offset > read_result.total_lines:
        warn = f"<system-reminder>Warning: the file exists but is shorter than the provided offset ({offset}). The file has {read_result.total_lines} lines.</system-reminder>"
        return message.ToolResultMessage(status="success", output_text=warn)

    read_result_str = _render_segment(read_result, line_cap=line_cap, max_chars=max_chars)
    ui_extra = _build_preview(read_result, offset)
    return message.ToolResultMessage(status="success", output_text=read_result_str, ui_extra=ui_extra)
