from __future__ import annotations

import asyncio
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from klaude_code.protocol import tools
from klaude_code.tool.core.abc import ToolConcurrencyPolicy, format_validation_error
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.core.offload import HeadTailBuffer, offload_tool_output
from klaude_code.tool.file import apply_patch as ap
from klaude_code.tool.file.edit_tool import EditTool
from klaude_code.tool.file.fs import resolve_existing_read_path, track_file_access, with_file_mutation_lock
from klaude_code.tool.file.read_handlers import _format_image_scale_hint
from klaude_code.tool.file.read_tool import ReadTool
from klaude_code.tool.file.write_tool import WriteTool


def _make_context(work_dir: Path) -> ToolContext:
    return ToolContext(
        file_tracker={},
        todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda _todos: None),
        session_id="s1",
        work_dir=work_dir,
    )


def test_concurrency_policies() -> None:
    assert ReadTool.metadata().concurrency_policy == ToolConcurrencyPolicy.CONCURRENT
    assert EditTool.metadata().concurrency_policy == ToolConcurrencyPolicy.CONCURRENT_WRITE
    assert WriteTool.metadata().concurrency_policy == ToolConcurrencyPolicy.CONCURRENT_WRITE


def test_read_path_recovery_and_nearest_parent_hint(tmp_path: Path) -> None:
    shot = tmp_path / "Screenshot 10.00.00\u202fAM.png"
    shot.write_bytes(b"x")
    requested = str(tmp_path / "Screenshot 10.00.00 AM.png")
    assert resolve_existing_read_path(requested) == str(shot)

    ctx = _make_context(tmp_path)
    (tmp_path / "alpha.py").write_text("x = 1\n", encoding="utf-8")
    result = asyncio.run(
        ReadTool.call_with_args(
            ReadTool.ReadArguments(file_path=str(tmp_path / "nonexistent" / "alpha_typo.py")),
            ctx,
        )
    )
    assert result.status == "error"
    assert "File does not exist." in result.output_text
    assert "Nearest existing directory:" in result.output_text
    assert "alpha.py" in result.output_text


def test_edit_trailing_ws_unicode_fuzzy_and_miss_hint(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("def greet():   \n    return \u201chello \u2014 world\u201d\n", encoding="utf-8")
    ctx = _make_context(tmp_path)
    track_file_access(ctx.file_tracker, str(target), read_complete=True)

    # Trailing-whitespace tolerant match + Unicode punctuation match
    res = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(target),
                old_string='def greet():\n    return "hello - world"',
                new_string='def greet():\n    return "hi"',
            ).model_dump_json(),
            ctx,
        )
    )
    assert res.status == "success"
    # Unchanged context line (`def greet():   `) keeps its original trailing spaces verbatim.
    assert target.read_text(encoding="utf-8") == "def greet():   \n    return \u201chi\u201d\n"

    # Already-applied hint when new_string already exists
    res_dup = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(target),
                old_string="def old_missing():",
                new_string="def greet():",
            ).model_dump_json(),
            ctx,
        )
    )
    assert res_dup.status == "error"
    assert "already appears in the file" in res_dup.output_text

    # Closest-lines voting hint
    res_near = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(target),
                old_string="def greet(wrong_arg):\n    return 123",
                new_string="def greet(x):\n    return x",
            ).model_dump_json(),
            ctx,
        )
    )
    assert res_near.status == "error"
    assert "Closest lines in file:" in res_near.output_text
    assert "def greet():" in res_near.output_text


def test_apply_patch_level4_unicode_matching() -> None:
    lines = ["intro", "title = \u201cHello \u2014 World\u201d", "outro"]
    idx, fuzz = ap.find_context_core(lines, ['title = "Hello - World"'], 0)
    assert idx == 1
    assert fuzz == 200


def test_per_file_mutation_lock_serializes_same_file_and_parallelizes_different_files(tmp_path: Path) -> None:
    a = str(tmp_path / "a.txt")
    b = str(tmp_path / "b.txt")

    async def _run() -> tuple[list[str], int]:
        events: list[str] = []
        active_different = 0
        max_parallel = 0

        async def _hold_same(tag: str) -> None:
            async with with_file_mutation_lock(a):
                events.append(f"start:{tag}")
                await asyncio.sleep(0.02)
                events.append(f"end:{tag}")

        await asyncio.gather(_hold_same("1"), _hold_same("2"))

        async def _hold_diff(path: str) -> None:
            nonlocal active_different, max_parallel
            async with with_file_mutation_lock(path):
                active_different += 1
                max_parallel = max(max_parallel, active_different)
                await asyncio.sleep(0.03)
                active_different -= 1

        await asyncio.gather(_hold_diff(a), _hold_diff(b))
        return events, max_parallel

    events, max_parallel = asyncio.run(_run())
    assert events in (["start:1", "end:1", "start:2", "end:2"], ["start:2", "end:2", "start:1", "end:1"])
    assert max_parallel == 2


def test_head_tail_buffer_and_offload_hint(tmp_path: Path) -> None:
    buf = HeadTailBuffer(max_bytes=10)
    buf.push(b"0123456789abcdefghij")
    out = buf.to_bytes()
    assert out.startswith(b"01234")
    assert out.endswith(b"fghij")
    assert b"10 bytes omitted" in out
    assert buf.omitted_bytes == 10

    big = "x" * 100
    res = offload_tool_output(
        big,
        tool_name=tools.BASH,
        max_length=40,
        head_chars=10,
        tail_chars=10,
        offload_dir=tmp_path,
    )
    assert res.was_truncated is True
    assert "Use Read (with offset/limit) or rg" in res.output
    assert res.offloaded_path is not None


def test_image_scale_hint_and_compact_validation_error(tmp_path: Path) -> None:
    orig_buf = BytesIO()
    Image.new("RGB", (2000, 1000), color="red").save(orig_buf, format="PNG")
    snap = tmp_path / "snap.png"
    Image.new("RGB", (1000, 500), color="red").save(snap, format="PNG")
    hint = _format_image_scale_hint(orig_buf.getvalue(), str(snap))
    assert hint is not None
    assert "original 2000x1000, displayed at 1000x500" in hint
    assert "2.00" in hint

    with pytest.raises(Exception) as exc_info:
        ReadTool.ReadArguments.model_validate_json("{}")
    formatted = format_validation_error(exc_info.value)
    assert "file_path:" in formatted
    assert "Please fix the arguments and retry." in formatted


def test_edit_blocker_empty_fuzzy_match_never_overwrites_file(tmp_path: Path) -> None:
    target = tmp_path / "keep.py"
    original = "\nkeep = 1\n"
    target.write_text(original, encoding="utf-8")
    ctx = _make_context(tmp_path)
    track_file_access(ctx.file_tracker, str(target), read_complete=True)

    res = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(target),
                old_string="\t",
                new_string="X",
                replace_all=True,
            ).model_dump_json(),
            ctx,
        )
    )
    assert res.status == "error"
    assert target.read_text(encoding="utf-8") == original


def test_edit_and_apply_patch_ambiguity_and_replace_all(tmp_path: Path) -> None:
    target = tmp_path / "dashes.txt"
    target.write_text("a\u2014b\na\u2013b\n", encoding="utf-8")
    ctx = _make_context(tmp_path)
    track_file_access(ctx.file_tracker, str(target), read_complete=True)

    # Single edit rejects ambiguous fuzzy candidates instead of silently editing the first.
    res_single = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(target),
                old_string="a-b",
                new_string="c-d",
                replace_all=False,
            ).model_dump_json(),
            ctx,
        )
    )
    assert res_single.status == "error"
    assert "Found 2 matches" in res_single.output_text

    # replace_all replaces both spans.
    res_all = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(target),
                old_string="a-b",
                new_string="c-d",
                replace_all=True,
            ).model_dump_json(),
            ctx,
        )
    )
    assert res_all.status == "success"
    assert target.read_text(encoding="utf-8") == "c-d\nc-d\n"

    # ApplyPatch rejects ambiguous Level 4 Unicode context.
    with pytest.raises(ap.DiffError, match="Ambiguous context"):
        ap.find_context_core(["a\u2014b", "a\u2013b"], ["a-b"], 0)


def test_head_tail_buffer_utf8_codepoint_safety() -> None:
    buf = HeadTailBuffer(max_bytes=4)
    buf.push("中文测试".encode())
    raw = buf.to_bytes()
    # Must decode strictly as valid UTF-8 without raising UnicodeDecodeError.
    decoded = raw.decode("utf-8", errors="strict")
    assert "bytes omitted" in decoded


def test_mutation_lock_registry_cleans_up_and_resolves_ambiguous_read_recovery(tmp_path: Path) -> None:
    from klaude_code.tool.file import fs as fs_mod

    p = str(tmp_path / "clean.txt")

    async def _use() -> None:
        async with with_file_mutation_lock(p):
            assert fs_mod._FILE_MUTATION_LOCKS

    asyncio.run(_use())
    assert not fs_mod._FILE_MUTATION_LOCKS

    # Two distinct fuzzy candidates must NOT silently pick one.
    (tmp_path / "shot 10\u202fAM's.png").write_bytes(b"1")
    (tmp_path / "shot 10 AM\u2019s.png").write_bytes(b"2")
    req = str(tmp_path / "shot 10 AM's.png")
    assert resolve_existing_read_path(req) == req


def test_numeric_dir_case_insensitive_lock_key_and_markdown_trailing_space_edit(tmp_path: Path) -> None:
    import sys

    from klaude_code.tool.file import fs as fs_mod

    num_dir = tmp_path / "123"
    num_dir.mkdir()
    if sys.platform == "darwin":
        assert fs_mod._canonical_lock_key(str(num_dir / "README")) == fs_mod._canonical_lock_key(
            str(num_dir / "readme")
        )

    # Intentional trailing spaces (e.g. Markdown hard line breaks) must be preserved when caller changes them.
    md = tmp_path / "doc.md"
    md.write_text("line one\nline two\n", encoding="utf-8")
    ctx = _make_context(tmp_path)
    track_file_access(ctx.file_tracker, str(md))
    res = asyncio.run(
        EditTool.call(
            EditTool.EditArguments(
                file_path=str(md),
                old_string="line one",
                new_string="line one  ",
            ).model_dump_json(),
            ctx,
        )
    )
    assert res.status == "success"
    assert md.read_text(encoding="utf-8") == "line one  \nline two\n"


def test_repeated_cancellation_keeps_file_lock_until_thread_write_finishes(tmp_path: Path) -> None:
    import threading

    from klaude_code.tool.file.fs import run_shielded_in_thread

    target = str(tmp_path / "shared.txt")
    entered = threading.Event()
    release = threading.Event()
    order: list[str] = []

    def _slow_write() -> str:
        order.append("w1_start")
        entered.set()
        release.wait(timeout=2.0)
        order.append("w1_end")
        return "ok"

    async def _run() -> None:
        async def _writer1() -> None:
            async with with_file_mutation_lock(target):
                _res, was_cancelled = await run_shielded_in_thread(_slow_write)
                if was_cancelled:
                    raise asyncio.CancelledError

        async def _writer2() -> None:
            async with with_file_mutation_lock(target):
                order.append("w2_acquired")

        t1 = asyncio.create_task(_writer1())
        while not entered.is_set():
            await asyncio.sleep(0.005)
        t2 = asyncio.create_task(_writer2())
        await asyncio.sleep(0.01)

        # Cancel writer1 twice while worker thread is still blocked.
        t1.cancel()
        await asyncio.sleep(0.01)
        t1.cancel()
        await asyncio.sleep(0.01)
        # writer2 MUST NOT have acquired the lock before writer1's disk write completes.
        assert "w2_acquired" not in order

        release.set()
        with pytest.raises(asyncio.CancelledError):
            await t1
        await t2

    asyncio.run(_run())
    assert order == ["w1_start", "w1_end", "w2_acquired"]
