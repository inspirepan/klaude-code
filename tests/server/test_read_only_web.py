import asyncio
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from klaude_code.protocol import message
from klaude_code.protocol.models.session_status import SessionActiveTurn
from klaude_code.server.read_only import create_read_only_app
from klaude_code.session import Session


def test_history_server_refreshes_disk_without_runtime(isolated_home: Path, tmp_path: Path) -> None:
    session = Session.create(work_dir=tmp_path)
    session.ensure_meta_exists()
    app = create_read_only_app(home_dir=isolated_home)
    assert not hasattr(app.state, "server_state")
    with TestClient(app) as client:
        first = client.get(f"/api/web/sessions/{session.id}/meta")
        assert first.status_code == 200
        assert "loaded" not in first.json()
        assert first.json()["line_count"] == 0

        async def append() -> None:
            session.append_history([message.UserMessage(parts=[message.TextPart(text="landed on disk")])])
            await session.wait_for_flush()

        asyncio.run(append())
        later = client.get(f"/api/web/sessions/{session.id}/meta").json()
        assert later["line_count"] > first.json()["line_count"]
        history = client.get(f"/api/web/sessions/{session.id}/history").json()
        assert "landed on disk" in str(history)
        rows = client.get("/api/web/sessions").json()["sessions"]
        assert rows[0]["id"] == session.id
        assert client.post("/api/headless/run", json={"prompt": "never execute"}).status_code == 404
        assert (
            client.post(f"/api/headless/sessions/{session.id}/send", json={"text": "never execute"}).status_code == 404
        )
        assert not hasattr(app.state, "server_state")
        assert client.get("/api/headless/sessions").status_code == 404


def test_web_reports_persisted_execution_without_declaring_it_offline(isolated_home: Path, tmp_path: Path) -> None:
    session = Session.create(work_dir=tmp_path)
    session.ensure_meta_exists()
    session.runtime.active_turn = SessionActiveTurn(id="persisted-turn", started=True)
    session.persist_runtime()
    with TestClient(create_read_only_app(home_dir=isolated_home)) as client:
        meta = client.get(f"/api/web/sessions/{session.id}/meta").json()
        assert "loaded" not in meta
        assert meta["status"]["execution"] == "running"
        assert meta["status"]["last_turn"] is None


def test_web_resolves_sessions_created_after_start_without_full_scan(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_read_only_app(home_dir=isolated_home)
    session = Session.create(work_dir=tmp_path)
    session.ensure_meta_exists()

    def reject_scan(*_args: object) -> None:
        raise AssertionError("target lookup scanned all session metadata")

    with TestClient(app) as client:
        with monkeypatch.context() as patch:
            patch.setattr("klaude_code.app.session_index._iter_meta_files", reject_scan)
            assert client.get(f"/api/web/sessions/{session.id}/meta").status_code == 200
        assert client.get("/api/web/sessions").json()["sessions"][0]["id"] == session.id

        path = Session.paths(tmp_path).meta_file(session.id)
        data = json.loads(path.read_text())
        data["deleted_at"] = 1.0
        path.write_text(json.dumps(data), encoding="utf-8")
        assert client.get(f"/api/web/sessions/{session.id}/meta").status_code == 404

        # Rewriting the on-disk session ID invalidates the old indexed session ID.
        session2 = Session.create(work_dir=tmp_path)
        session2.ensure_meta_exists()
        assert client.get("/api/web/sessions").status_code == 200
        assert client.get(f"/api/web/sessions/{session2.id}/meta").status_code == 200
        path2 = Session.paths(tmp_path).meta_file(session2.id)
        data2 = json.loads(path2.read_text())
        data2["id"] = "renamed-other-id"
        path2.write_text(json.dumps(data2), encoding="utf-8")
        assert client.get(f"/api/web/sessions/{session2.id}/meta").status_code == 404


def test_web_list_hydrates_only_newest_visible_rows(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for session_id, updated_at, archived in [("old", 1, False), ("latest", 2, False), ("archived", 3, True)]:
        path = Session.paths(tmp_path).meta_file(session_id)
        path.parent.mkdir(parents=True)
        path.write_text(
            json.dumps({"work_dir": str(tmp_path), "updated_at": updated_at, "archived": archived}), encoding="utf-8"
        )
    load_meta = Session.load_meta
    loaded = []

    def track_load(session_id: str, work_dir: Path) -> Session:
        loaded.append(session_id)
        return load_meta(session_id, work_dir)

    monkeypatch.setattr(Session, "load_meta", track_load)
    with TestClient(create_read_only_app(home_dir=isolated_home)) as client:
        rows = client.get("/api/web/sessions", params={"limit": 1}).json()["sessions"]
    assert [row["id"] for row in rows] == loaded == ["latest"]
