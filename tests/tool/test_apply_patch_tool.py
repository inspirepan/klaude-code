import asyncio
import json
import os
import sys
import tempfile
import unittest
from codecs import BOM_UTF8
from pathlib import Path
from typing import Any

import pytest

from klaude_code.protocol.models import DiffUIExtra

# Ensure imports from src/
ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = ROOT / "src"
if SRC_DIR.is_dir() and str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from klaude_code.session.session import Session  # noqa: E402
from klaude_code.tool import ApplyPatchTool  # noqa: E402
from klaude_code.tool.core.context import ToolContext, build_todo_context  # noqa: E402


def arun(coro: Any) -> Any:
    return asyncio.run(coro)


def _tool_context() -> ToolContext:
    session = Session(work_dir=Path.cwd())
    return ToolContext(
        file_tracker=session.file_tracker,
        todo_context=build_todo_context(session),
        session_id=session.id,
        work_dir=Path.cwd(),
        file_change_summary=session.file_change_summary,
    )


class BaseTempDirTest(unittest.TestCase):
    def setUp(self) -> None:
        self._orig_cwd = os.getcwd()
        self._tmp = tempfile.TemporaryDirectory()
        os.chdir(self._tmp.name)

    def tearDown(self) -> None:
        os.chdir(self._orig_cwd)
        self._tmp.cleanup()


class TestApplyPatchTool(BaseTempDirTest):
    def test_apply_patch_add_file(self) -> None:
        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Add File: sample.txt",
                "+hello",
                "+world",
                "*** End Patch",
            ]
        )
        payload = json.dumps({"patch": patch_content})

        result = arun(ApplyPatchTool.call(payload, _tool_context()))

        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "Done!")
        self.assertIsInstance(result.ui_extra, DiffUIExtra)
        assert isinstance(result.ui_extra, DiffUIExtra)
        self.assertEqual(result.ui_extra.files[0].file_path, "sample.txt")
        assert result.ui_extra.raw_unified_diff is not None
        self.assertIn("--- /dev/null", result.ui_extra.raw_unified_diff)
        self.assertIn("+++ sample.txt", result.ui_extra.raw_unified_diff)
        added_lines = [line for line in result.ui_extra.files[0].lines if line.kind == "add"]
        self.assertTrue(any("hello" in "".join(span.text for span in line.spans) for line in added_lines))
        self.assertTrue(Path("sample.txt").exists())
        self.assertEqual(Path("sample.txt").read_text(), "hello\nworld")

    def test_apply_patch_update_file(self) -> None:
        with open("data.txt", "w", encoding="utf-8") as handle:
            handle.write("old line\nkeep\n")

        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: data.txt",
                "-old line",
                "+new line",
                " keep",
                "*** End Patch",
            ]
        )
        payload = json.dumps({"patch": patch_content})

        result = arun(ApplyPatchTool.call(payload, _tool_context()))

        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "Done!")
        self.assertIsInstance(result.ui_extra, DiffUIExtra)
        assert isinstance(result.ui_extra, DiffUIExtra)
        self.assertEqual(result.ui_extra.files[0].file_path, "data.txt")
        assert result.ui_extra.raw_unified_diff is not None
        self.assertIn("--- data.txt", result.ui_extra.raw_unified_diff)
        self.assertIn("+++ data.txt", result.ui_extra.raw_unified_diff)
        removed_lines = [line for line in result.ui_extra.files[0].lines if line.kind == "remove"]
        added_lines = [line for line in result.ui_extra.files[0].lines if line.kind == "add"]
        self.assertTrue(any("".join(span.text for span in line.spans) == "old line" for line in removed_lines))
        self.assertTrue(any("".join(span.text for span in line.spans) == "new line" for line in added_lines))
        self.assertEqual(Path("data.txt").read_text(), "new line\nkeep\n")

    def test_apply_patch_delete_file_renders_summary_without_content(self) -> None:
        Path("obsolete.txt").write_text("removed\ncontent\n", encoding="utf-8")
        context = _tool_context()
        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Delete File: obsolete.txt",
                "*** End Patch",
            ]
        )

        result = arun(ApplyPatchTool.call(json.dumps({"patch": patch_content}), context))

        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "Done!")
        self.assertIsInstance(result.ui_extra, DiffUIExtra)
        assert isinstance(result.ui_extra, DiffUIExtra)
        self.assertEqual(len(result.ui_extra.files), 1)
        file_diff = result.ui_extra.files[0]
        self.assertEqual(file_diff.file_path, "obsolete.txt")
        self.assertEqual(file_diff.change_type, "delete")
        self.assertEqual(file_diff.stats_remove, 2)
        self.assertEqual(file_diff.lines, [])
        self.assertNotIn("removed", result.ui_extra.raw_unified_diff or "")
        self.assertNotIn("content", result.ui_extra.raw_unified_diff or "")
        self.assertFalse(Path("obsolete.txt").exists())
        assert context.file_change_summary is not None
        self.assertEqual(context.file_change_summary.deleted_files, [str(Path("obsolete.txt").resolve())])
        self.assertEqual(context.file_change_summary.diff_lines_removed, 2)

    def test_apply_patch_add_file_absolute_path(self) -> None:
        absolute_path = os.path.join(self._tmp.name, "absolute.txt")
        patch_content = "\n".join(
            [
                "*** Begin Patch",
                f"*** Add File: {absolute_path}",
                "+hello",
                "*** End Patch",
            ]
        )
        payload = json.dumps({"patch": patch_content})

        result = arun(ApplyPatchTool.call(payload, _tool_context()))

        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "Done!")
        self.assertTrue(Path(absolute_path).exists())
        self.assertEqual(Path(absolute_path).read_text(), "hello")

    def test_apply_patch_records_created_edited_deleted_and_diff_totals(self) -> None:
        Path("edit.txt").write_text("old\nkeep\n", encoding="utf-8")
        Path("delete.txt").write_text("gone\nnow\n", encoding="utf-8")
        session = Session(work_dir=Path.cwd())
        context = ToolContext(
            file_tracker=session.file_tracker,
            todo_context=build_todo_context(session),
            session_id=session.id,
            work_dir=Path.cwd(),
            file_change_summary=session.file_change_summary,
        )

        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Add File: created.md",
                "+hello",
                "+world",
                "*** Update File: edit.txt",
                "-old",
                "+new",
                " keep",
                "*** Delete File: delete.txt",
                "*** End Patch",
            ]
        )

        result = arun(ApplyPatchTool.call(json.dumps({"patch": patch_content}), context))

        self.assertEqual(result.status, "success")
        self.assertEqual(session.file_change_summary.created_files, [str(Path("created.md").resolve())])
        self.assertEqual(session.file_change_summary.edited_files, [str(Path("edit.txt").resolve())])
        self.assertEqual(session.file_change_summary.deleted_files, [str(Path("delete.txt").resolve())])
        self.assertEqual(session.file_change_summary.diff_lines_added, 3)
        self.assertEqual(session.file_change_summary.diff_lines_removed, 3)
        self.assertIsInstance(result.ui_extra, DiffUIExtra)
        assert isinstance(result.ui_extra, DiffUIExtra)
        self.assertEqual(
            [(file.file_path, file.change_type) for file in result.ui_extra.files],
            [("created.md", "add"), ("edit.txt", "update"), ("delete.txt", "delete")],
        )
        self.assertEqual(result.ui_extra.files[2].lines, [])

    def test_apply_patch_partially_applies_other_files_when_one_file_fails(self) -> None:
        Path("file1.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        Path("file2.txt").write_text("one\ntwo\n", encoding="utf-8")
        session = Session(work_dir=Path.cwd())
        context = ToolContext(
            file_tracker=session.file_tracker,
            todo_context=build_todo_context(session),
            session_id=session.id,
            work_dir=Path.cwd(),
            file_change_summary=session.file_change_summary,
        )

        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: file1.txt",
                "-alpha",
                "+ALPHA",
                " beta",
                "*** Update File: file1.txt",
                "-gamma",
                "+GAMMA",
                " beta",
                "*** Update File: file2.txt",
                "-one",
                "+ONE",
                " two",
                "*** End Patch",
            ]
        )

        result = arun(ApplyPatchTool.call(json.dumps({"patch": patch_content}), context))

        self.assertEqual(result.status, "success")
        self.assertIn("Applied changes:", result.output_text)
        self.assertIn("- file2.txt", result.output_text)
        self.assertIn("Failed changes:", result.output_text)
        self.assertIn("- file1.txt:", result.output_text)
        self.assertEqual(Path("file1.txt").read_text(encoding="utf-8"), "alpha\nbeta\n")
        self.assertEqual(Path("file2.txt").read_text(encoding="utf-8"), "ONE\ntwo\n")
        self.assertEqual(session.file_change_summary.edited_files, [str(Path("file2.txt").resolve())])
        self.assertIsInstance(result.ui_extra, DiffUIExtra)
        assert isinstance(result.ui_extra, DiffUIExtra)
        self.assertEqual([file.file_path for file in result.ui_extra.files], ["file2.txt"])

    def test_apply_patch_repeated_successful_updates_report_net_file_change(self) -> None:
        Path("data.txt").write_text("alpha\nbeta\n", encoding="utf-8")
        session = Session(work_dir=Path.cwd())
        context = ToolContext(
            file_tracker=session.file_tracker,
            todo_context=build_todo_context(session),
            session_id=session.id,
            work_dir=Path.cwd(),
            file_change_summary=session.file_change_summary,
        )

        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: data.txt",
                "-alpha",
                "+ALPHA",
                " beta",
                "*** Update File: data.txt",
                "-ALPHA",
                "+OMEGA",
                " beta",
                "*** End Patch",
            ]
        )

        result = arun(ApplyPatchTool.call(json.dumps({"patch": patch_content}), context))

        self.assertEqual(result.status, "success")
        self.assertEqual(result.output_text, "Done!")
        self.assertEqual(Path("data.txt").read_text(encoding="utf-8"), "OMEGA\nbeta\n")
        self.assertEqual(session.file_change_summary.edited_files, [str(Path("data.txt").resolve())])
        self.assertEqual(session.file_change_summary.diff_lines_added, 1)
        self.assertEqual(session.file_change_summary.diff_lines_removed, 1)
        self.assertIsInstance(result.ui_extra, DiffUIExtra)
        assert isinstance(result.ui_extra, DiffUIExtra)
        self.assertEqual([file.file_path for file in result.ui_extra.files], ["data.txt"])

    def test_apply_patch_partial_success_reports_renamed_path(self) -> None:
        Path("rename-me.txt").write_text("alpha\n", encoding="utf-8")
        Path("broken.txt").write_text("beta\n", encoding="utf-8")
        session = Session(work_dir=Path.cwd())
        context = ToolContext(
            file_tracker=session.file_tracker,
            todo_context=build_todo_context(session),
            session_id=session.id,
            work_dir=Path.cwd(),
            file_change_summary=session.file_change_summary,
        )

        patch_content = "\n".join(
            [
                "*** Begin Patch",
                "*** Update File: rename-me.txt",
                "*** Move to: moved.txt",
                "-alpha",
                "+ALPHA",
                "*** Update File: broken.txt",
                "-missing",
                "+BETA",
                "*** End Patch",
            ]
        )

        result = arun(ApplyPatchTool.call(json.dumps({"patch": patch_content}), context))

        self.assertEqual(result.status, "success")
        self.assertIn("Applied changes:", result.output_text)
        self.assertIn("- rename-me.txt -> moved.txt", result.output_text)
        self.assertIn("Failed changes:", result.output_text)
        self.assertTrue(Path("moved.txt").exists())
        self.assertFalse(Path("rename-me.txt").exists())


@pytest.mark.parametrize("bom,newline", [(BOM_UTF8, b"\r\n"), (BOM_UTF8, b"\n"), (b"", b"\r\n")])
def test_apply_patch_preserves_source_bom_and_line_endings(tmp_path: Path, bom: bytes, newline: bytes) -> None:
    target = tmp_path / "source.txt"
    target.write_bytes(bom + newline.join([b"first", b"second", b"third"]))
    session = Session(work_dir=tmp_path)
    context = ToolContext(
        file_tracker=session.file_tracker,
        todo_context=build_todo_context(session),
        session_id=session.id,
        work_dir=tmp_path,
    )
    patch = "\n".join(
        [
            "*** Begin Patch",
            "*** Update File: source.txt",
            "*** Move to: target.txt",
            "-first",
            "+FIRST",
            " second",
            "*** End Patch",
        ]
    )

    result = arun(ApplyPatchTool.call(json.dumps({"patch": patch}), context))

    assert result.status == "success"
    assert not target.exists()
    assert (tmp_path / "target.txt").read_bytes() == bom + newline.join([b"FIRST", b"second", b"third"])


def test_apply_patch_counts_only_persisted_changes_on_write_failure(tmp_path: Path) -> None:
    (tmp_path / "blocked").mkdir()
    session = Session(work_dir=tmp_path)
    context = ToolContext(
        file_tracker=session.file_tracker,
        todo_context=build_todo_context(session),
        session_id=session.id,
        work_dir=tmp_path,
        file_change_summary=session.file_change_summary,
    )
    patch = "\n".join(
        ["*** Begin Patch", "*** Add File: first.txt", "+saved", "*** Add File: blocked", "+failed", "*** End Patch"]
    )

    result = arun(ApplyPatchTool.call(json.dumps({"patch": patch}), context))

    assert result.status == "error"
    assert "Applied changes:\n- first.txt" in (result.output_text or "")
    assert "Failed changes:\n- blocked:" in (result.output_text or "")
    assert (tmp_path / "first.txt").read_text(encoding="utf-8") == "saved"
    assert (tmp_path / "blocked").is_dir()
    summary = session.file_change_summary
    assert summary.created_files == [str(tmp_path / "first.txt")]
    assert summary.diff_lines_added == 1
    assert isinstance(result.ui_extra, DiffUIExtra)
    assert [file.file_path for file in result.ui_extra.files] == ["first.txt"]


if __name__ == "__main__":
    unittest.main()


@pytest.mark.parametrize("target_exists", [False, True])
def test_apply_patch_reports_written_move_target_when_source_removal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_exists: bool
) -> None:
    source = tmp_path / "source.txt"
    target = tmp_path / "target.txt"
    source.write_text("source\n", encoding="utf-8")
    if target_exists:
        target.write_text("overwritten\n", encoding="utf-8")
    session = Session(work_dir=tmp_path)
    context = ToolContext(
        file_tracker=session.file_tracker,
        todo_context=build_todo_context(session),
        session_id=session.id,
        work_dir=tmp_path,
        file_change_summary=session.file_change_summary,
    )

    def deny_remove(path: str) -> None:
        assert path == str(source)
        raise PermissionError("source is protected")

    monkeypatch.setattr("klaude_code.tool.file.apply_patch_tool.os.remove", deny_remove)
    patch = "\n".join(
        [
            "*** Begin Patch",
            "*** Update File: source.txt",
            "*** Move to: target.txt",
            "-source",
            "+updated",
            "*** End Patch",
        ]
    )

    result = arun(ApplyPatchTool.call(json.dumps({"patch": patch}), context))

    assert result.status == "error"
    assert "Applied changes:\n- target.txt" in result.output_text
    assert "Failed changes:\n- source.txt: source is protected" in result.output_text
    assert source.read_text(encoding="utf-8") == "source\n"
    assert target.read_text(encoding="utf-8") == "updated\n"
    summary = session.file_change_summary
    assert summary.edited_files == ([str(target)] if target_exists else [])
    assert summary.created_files == ([] if target_exists else [str(target)])
    assert summary.deleted_files == []
    assert summary.file_diffs[str(target)].model_dump() == {"added": 1, "removed": int(target_exists)}
    assert isinstance(result.ui_extra, DiffUIExtra)
    assert [file.file_path for file in result.ui_extra.files] == ["target.txt"]
    assert "+updated" in result.ui_extra.raw_unified_diff
    assert ("-overwritten" in result.ui_extra.raw_unified_diff) is target_exists
