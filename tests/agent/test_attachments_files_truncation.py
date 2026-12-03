"""Tests for <system-reminder> truncation in agent/attachments/files.py."""

from __future__ import annotations

import asyncio
import os
from codecs import BOM_UTF16_LE
from pathlib import Path

import pytest

from klaude_code.agent.attachments import files as files_attachment
from klaude_code.agent.attachments import state as attachment_state
from klaude_code.agent.attachments.state import build_attachment_tool_context
from klaude_code.const import ATTACHMENT_DIFF_MAX_LINES, ATTACHMENT_DIFF_SOURCE_MAX_BYTES
from klaude_code.protocol import message
from klaude_code.protocol.models import FileStatus
from klaude_code.session.session import Session
from klaude_code.tool.file.read_tool import ReadTool


@pytest.mark.parametrize("initial", [BOM_UTF16_LE + "old text\r\n".encode("utf-16-le"), b"old text \xff\r\n"])
def test_external_change_rehashes_only_when_metadata_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial: bytes
) -> None:
    target = tmp_path / "tracked.txt"
    target.write_bytes(initial)
    session = Session(work_dir=tmp_path)
    args = ReadTool.ReadArguments(file_path=str(target))
    result = asyncio.run(ReadTool.call_with_args(args, build_attachment_tool_context(session)))
    assert result.status == "success"

    original_hash = attachment_state.compute_file_content_sha256
    accesses: list[str] = []

    def count_hashes(file_path: str) -> str | None:
        accesses.append(file_path)
        return original_hash(file_path)

    monkeypatch.setattr(attachment_state, "compute_file_content_sha256", count_hashes)
    assert asyncio.run(files_attachment.file_changed_externally_attachment(session)) is None
    assert accesses == []

    touched = target.stat().st_mtime_ns + 2_000_000_000
    os.utime(target, ns=(touched, touched))
    assert asyncio.run(files_attachment.file_changed_externally_attachment(session)) is None
    assert asyncio.run(files_attachment.file_changed_externally_attachment(session)) is None
    assert accesses == [str(target)]

    addition = "new line\r\n"
    encoding = "utf-16-le" if initial.startswith(BOM_UTF16_LE) else "utf-8"
    target.write_bytes(initial + addition.encode(encoding))
    os.utime(target, ns=(touched, touched))
    changed = asyncio.run(files_attachment.file_changed_externally_attachment(session))
    assert changed is not None
    assert "new line" in message.join_text_parts(changed.parts)
    assert asyncio.run(files_attachment.file_changed_externally_attachment(session)) is None
    assert accesses == [str(target), str(target)]
    explicit_read = asyncio.run(ReadTool.call_with_args(args, build_attachment_tool_context(session)))
    assert "2→new line" in (explicit_read.output_text or "")


def test_compute_diff_snippet_truncates_long_diff_with_read_hint(tmp_path: Path) -> None:
    file_path = tmp_path / "big.txt"

    old_lines = [f"old line {i}" for i in range(3 * ATTACHMENT_DIFF_MAX_LINES)]
    new_lines = [f"new line {i}" for i in range(3 * ATTACHMENT_DIFF_MAX_LINES)]

    snippet = files_attachment._compute_diff_snippet(  # pyright: ignore[reportPrivateUsage]
        "\n".join(old_lines),
        "\n".join(new_lines),
        str(file_path),
    )

    visible_lines = snippet.splitlines()
    # Truncation notice lives at the tail, so the head must be at least the line cap.
    assert sum(1 for line in visible_lines if line.startswith(("  ", "       "))) <= ATTACHMENT_DIFF_MAX_LINES
    assert "more diff lines omitted" in snippet
    assert "Read tool with offset/limit" in snippet
    assert str(file_path) in snippet


def test_compute_diff_snippet_skips_when_source_too_large(tmp_path: Path) -> None:
    file_path = tmp_path / "huge.html"

    # Produce content where old+new comfortably exceeds the skip threshold.
    half = ATTACHMENT_DIFF_SOURCE_MAX_BYTES
    old_content = "a" * half
    new_content = "b" * half

    snippet = files_attachment._compute_diff_snippet(  # pyright: ignore[reportPrivateUsage]
        old_content,
        new_content,
        str(file_path),
    )

    assert "diff skipped" in snippet
    assert str(file_path) in snippet
    assert "Read tool with offset/limit" in snippet
    # The bulk content must not leak into the reminder.
    assert "a" * 1024 not in snippet
    assert "b" * 1024 not in snippet
    assert len(snippet) < 1024


def test_compute_diff_snippet_skips_when_utf8_bytes_exceed_limit(tmp_path: Path) -> None:
    file_path = tmp_path / "utf8.txt"

    # Each Chinese character uses 3 bytes in UTF-8, so the byte budget is
    # exceeded even though the Python character count stays below the limit.
    chars_per_side = ATTACHMENT_DIFF_SOURCE_MAX_BYTES // 4
    old_content = "旧" * chars_per_side
    new_content = "新" * chars_per_side

    snippet = files_attachment._compute_diff_snippet(  # pyright: ignore[reportPrivateUsage]
        old_content,
        new_content,
        str(file_path),
    )

    assert "diff skipped" in snippet
    assert "Read tool with offset/limit" in snippet
    assert str(file_path) in snippet


def test_compute_diff_snippet_small_diff_unchanged(tmp_path: Path) -> None:
    file_path = tmp_path / "small.txt"
    snippet = files_attachment._compute_diff_snippet(  # pyright: ignore[reportPrivateUsage]
        "hello\nworld\n",
        "hello\nmars\n",
        str(file_path),
    )
    assert "Use the Read tool" not in snippet
    assert "diff skipped" not in snippet
    assert "mars" in snippet


def test_file_changed_externally_attachment_caps_reminder_size(tmp_path: Path, isolated_home: Path) -> None:
    del isolated_home

    async def _test() -> None:
        file_path = tmp_path / "page.html"

        # Sized to stay under ReadTool's internal caps (READ_GLOBAL_LINE_CAP=2000,
        # READ_MAX_CHARS=50000) so that cached_content gets populated after the
        # Read dispatched inside file_changed_externally_attachment. Every line
        # is different, so the resulting diff is well over ATTACHMENT_DIFF_MAX_LINES.
        old_content = "\n".join(f"old-{i:04d}" for i in range(1500))
        new_content = "\n".join(f"new-{i:04d}" for i in range(1500))

        file_path.write_text(new_content, encoding="utf-8")

        session = Session(work_dir=tmp_path)
        session.file_tracker[str(file_path)] = FileStatus(
            mtime=0.0,
            content_sha256="deadbeef",
            cached_content=old_content,
            read_complete=True,
        )

        reminder = await files_attachment.file_changed_externally_attachment(session)
        assert reminder is not None
        text = message.join_text_parts(reminder.parts)

        # In the regression case this reminder was ~1.85 MB. With the line cap
        # in place the diff + notice should be a small fraction of the source.
        assert len(text) < 200 * 1024, f"reminder unexpectedly large: {len(text)} bytes"
        assert "more diff lines omitted" in text
        assert "Read tool with offset/limit" in text
        assert str(file_path) in text

        read_result = await ReadTool.call_with_args(
            ReadTool.ReadArguments(file_path=str(file_path), offset=1, limit=2),
            build_attachment_tool_context(session),
        )
        assert read_result.status == "success"
        assert "File unchanged since last read" not in read_result.output_text
        assert "new-0000" in read_result.output_text

    asyncio.run(_test())


def test_external_change_diffs_short_lines_beside_a_truncated_line(tmp_path: Path) -> None:
    async def _test() -> None:
        target = tmp_path / "tracked.txt"
        long_line = "x" * ATTACHMENT_DIFF_SOURCE_MAX_BYTES
        target.write_text(f"{long_line}\nold short line\n", encoding="utf-8")
        session = Session(work_dir=tmp_path)
        args = ReadTool.ReadArguments(file_path=str(target))
        context = build_attachment_tool_context(session)
        for _ in range(2):
            result = await ReadTool.call_with_args(args, context)
            assert "2→old short line" in result.output_text
        assert not session.file_tracker[str(target)].read_complete

        target.write_text(f"{long_line}\nnew short line\n", encoding="utf-8")
        reminder = await files_attachment.file_changed_externally_attachment(session)

        assert reminder is not None
        text = message.join_text_parts(reminder.parts)
        assert "-\told short line" in text
        assert "+\tnew short line" in text
        assert len(text) < 5000
        result = await ReadTool.call_with_args(args, context)
        assert "2→new short line" in result.output_text

    asyncio.run(_test())


@pytest.mark.parametrize("legacy", [False, True])
def test_external_change_detects_same_size_rewrite_with_original_mtime(tmp_path: Path, legacy: bool) -> None:
    async def _test() -> None:
        target = tmp_path / "tracked.txt"
        target.write_text("before\n", encoding="utf-8")
        session = Session(work_dir=tmp_path)
        args = ReadTool.ReadArguments(file_path=str(target))
        context = build_attachment_tool_context(session)
        assert (await ReadTool.call_with_args(args, context)).status == "success"
        original = target.stat()
        if legacy:
            tracked = session.file_tracker[str(target)]
            session.file_tracker[str(target)] = FileStatus(
                mtime=tracked.mtime,
                mtime_ns=tracked.mtime_ns,
                size=tracked.size,
                content_sha256=tracked.content_sha256,
                cached_content=tracked.cached_content,
                read_complete=True,
            )

        target.write_text("edited\n", encoding="utf-8")
        os.utime(target, ns=(original.st_atime_ns, original.st_mtime_ns))
        rewritten = target.stat()
        assert (rewritten.st_mtime_ns, rewritten.st_size) == (original.st_mtime_ns, original.st_size)

        reminder = await files_attachment.file_changed_externally_attachment(session)
        assert reminder is not None
        assert "+\tedited" in message.join_text_parts(reminder.parts)
        assert await files_attachment.file_changed_externally_attachment(session) is None

    asyncio.run(_test())
