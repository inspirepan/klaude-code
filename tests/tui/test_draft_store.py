import os
import stat
import time
from pathlib import Path

import pytest

from klaude_code.const import project_key_from_path
from klaude_code.tui import workspace
from klaude_code.tui.input.draft_store import SessionDraftStore


def test_drafts_are_session_local_and_persist_across_store_instances(tmp_path: Path) -> None:
    writer = SessionDraftStore(tmp_path)
    reader = SessionDraftStore(tmp_path)
    assert reader.load("a") is None

    writer.save("a", "  draft\r\n你好\n")
    writer.save("b", "another draft")
    assert reader.load("a") == "  draft\r\n你好\n"
    assert reader.load("b") == "another draft"

    writer.clear("a")
    writer.clear("a")
    assert reader.load("a") is None
    assert reader.load("b") == "another draft"


def test_default_location_is_scoped_to_active_workspace(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    one = tmp_path / "one"
    two = tmp_path / "two"
    monkeypatch.setattr(workspace, "_active_work_dir", one)
    SessionDraftStore().save("session-1", "draft one")
    monkeypatch.setattr(workspace, "_active_work_dir", two)
    SessionDraftStore().save("session-1", "draft two")

    projects = isolated_home / ".klaude" / "projects"
    assert (projects / project_key_from_path(one) / "input/drafts/session-1.txt").read_text() == "draft one"
    assert (projects / project_key_from_path(two) / "input/drafts/session-1.txt").read_text() == "draft two"
    assert SessionDraftStore().load("session-1") == "draft two"


@pytest.mark.parametrize("empty", ["", " \t\n　"])
def test_saving_blank_input_clears_existing_draft(tmp_path: Path, empty: str) -> None:
    store = SessionDraftStore(tmp_path)
    store.save("session", "old draft")
    store.save("session", empty)

    assert store.load("session") is None
    assert list(tmp_path.iterdir()) == []


def test_overwrite_replaces_private_file_atomically(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = SessionDraftStore(tmp_path)
    store.save("session", "old draft")
    replace = os.replace

    def check_before_replace(source: Path, target: Path) -> None:
        assert source.parent == target.parent == tmp_path
        assert target.read_text() == "old draft"
        assert source.read_text() == "updated draft"
        if os.name == "posix":
            assert stat.S_IMODE(source.stat().st_mode) == 0o600
        replace(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", check_before_replace)
        store.save("session", "updated draft")

    assert store.load("session") == "updated draft"
    assert list(tmp_path.iterdir()) == [tmp_path / "session.txt"]


def test_failed_replace_leaves_previous_draft_and_cleans_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SessionDraftStore(tmp_path)
    store.save("session", "old draft")

    def fail_replace(_source: Path, _target: Path) -> None:
        raise OSError("disk error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_replace)
        store.save("session", "updated draft")

    assert store.load("session") == "old draft"
    assert list(tmp_path.iterdir()) == [tmp_path / "session.txt"]


def test_save_prunes_stale_drafts_only(tmp_path: Path) -> None:
    store = SessionDraftStore(tmp_path)
    store.save("stale", "expired draft")
    store.save("fresh", "still relevant")
    cutoff = time.time() - 7 * 24 * 60 * 60
    os.utime(tmp_path / "stale.txt", (cutoff - 30, cutoff - 30))
    os.utime(tmp_path / "fresh.txt", (cutoff + 30, cutoff + 30))
    unrelated = tmp_path / "unrelated.json"
    unrelated.write_text("{}")
    os.utime(unrelated, (cutoff - 30, cutoff - 30))

    store.save("current", "new draft")

    assert store.load("stale") is None
    assert store.load("fresh") == "still relevant"
    assert store.load("current") == "new draft"
    assert unrelated.exists()


def test_unsafe_session_ids_map_to_distinct_files_inside_store(tmp_path: Path) -> None:
    directory = tmp_path / "drafts"
    store = SessionDraftStore(directory)
    outside = tmp_path / "session.txt"
    outside.write_text("outside")
    store.save("session", "safe id")
    store.save("../session", "relative traversal")
    absolute_id = str(tmp_path / "session")
    store.save(absolute_id, "absolute traversal")
    store.save("bad\\path\0雪", "other unsafe characters")

    assert {path.read_text() for path in directory.iterdir()} == {
        "safe id",
        "relative traversal",
        "absolute traversal",
        "other unsafe characters",
    }
    assert store.load("../session") == "relative traversal"
    assert store.load(absolute_id) == "absolute traversal"
    store.clear("../session")
    assert store.load("session") == "safe id"
    assert outside.read_text() == "outside"


def test_oversized_drafts_leave_previous_version_intact(tmp_path: Path) -> None:
    store = SessionDraftStore(tmp_path)
    text = "é" * (128 * 1024)
    store.save("session", text)
    store.save("session", text + "é")

    assert store.load("session") == text
    (tmp_path / "oversized.txt").write_text(text + "é", encoding="utf-8")
    assert store.load("oversized") is None


def test_filesystem_and_decoding_errors_are_nonfatal(tmp_path: Path) -> None:
    bad_file = tmp_path / "malformed.txt"
    bad_file.write_bytes(b"\xff")
    assert SessionDraftStore(tmp_path).load("malformed") is None

    inaccessible = SessionDraftStore(bad_file)
    inaccessible.save("session", "draft")
    inaccessible.clear("session")
    assert inaccessible.load("session") is None
