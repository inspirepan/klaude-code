"""Exercise the Blood endpoint through the unchanged Python IPC implementation."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import select
import shutil
import socket
import stat
import subprocess
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from klaude_code.app.peer_endpoint import (
    EndpointRecord,
    PeerEndpoint,
    call_endpoint,
    endpoint_directory,
    registered_endpoints,
)
from klaude_code.cli import process_client
from klaude_code.protocol import message
from klaude_code.protocol.models.session_status import SessionActiveTurn, SessionStatus
from klaude_code.protocol.peer import PeerMessage, PeerReceipt
from klaude_code.session import Session
from klaude_code.session.store import close_default_store

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    compiler = os.getenv("BLOOD") or str(ROOT / "build/toolchain/blood")
    if not Path(compiler).is_file():
        compiler = shutil.which("blood") or ""
    if not compiler:
        pytest.skip("Blood toolchain missing")
    binary = tmp_path_factory.mktemp("native-peer") / "peer-probe"
    driver = Path(__file__).with_name("probe.blood")
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", driver, binary, "session", "peer"],
        env={**os.environ, "BLOOD": str(Path(compiler).resolve())},
        check=True,
        timeout=120,
    )
    return binary


def invoke(probe: Path, mode: str, **params: Any) -> Any:
    result = subprocess.run(
        [probe, mode],
        input=json.dumps(params),
        text=True,
        check=True,
        capture_output=True,
        timeout=8,
        env={"HOME": str(Path.home()), "PATH": os.environ["PATH"], "KLAUDE_SESSION_ID": "forged"},
    )
    return json.loads(result.stdout)


def query(probe: Path, op: str, **params: Any) -> Any:
    return invoke(probe, "query", op=op, params=params)


def info(sid: str, work: Path, **fields: Any) -> dict[str, Any]:
    return {"session_id": sid, "work_dir": str(work), "state": "idle", **fields}


def rpc(record: EndpointRecord, method: str, **payload: Any) -> Any:
    return asyncio.run(asyncio.wait_for(call_endpoint(record, method, **payload), 5))


@contextlib.contextmanager
def serve(probe: Path, sessions: list[dict[str, Any]], **options: Any) -> Iterator[EndpointRecord]:
    with subprocess.Popen(
        [probe, "serve"],
        env={"HOME": str(Path.home()), "PATH": os.environ["PATH"]},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as child:
        assert child.stdin and child.stdout
        try:
            child.stdin.write(json.dumps({"sessions": sessions, **options}))
            child.stdin.close()
            assert select.select([child.stdout], [], [], 5)[0] and child.stdout.readline() == "ready\n"
            record = next(r for r in registered_endpoints() if r.pid == child.pid)
            yield record
            if options.get("shutdown"):
                assert child.wait(3) == 0
            elif child.poll() is None:
                current = next(r for r in registered_endpoints() if r.pid == child.pid)
                rpc(record, "stop", session_id=current.sessions[0].session_id)
                assert child.wait(3) == 0
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(3)


def test_python_discovery_refresh_authentication_and_cleanup(probe: Path, tmp_path: Path, isolated_home: Path) -> None:
    child = info(
        "child", tmp_path, parent_session_id="parent", sub_agent_state={"sub_agent_desc": "Review"}, title="Title"
    )
    with serve(probe, [child, info("parent", tmp_path)]) as record:
        path = endpoint_directory() / f"{record.id}.json"
        expected = hashlib.sha256(str(isolated_home).encode()).hexdigest()[:12]
        sock = Path(record.socket_path)
        assert sock == Path(f"/tmp/klaude-{os.getuid()}-{expected}/{record.id[:16]}.sock")
        assert len(record.token) == 64 and len(record.id) == 32
        assert stat.S_IMODE(sock.parent.stat().st_mode) == stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(sock.stat().st_mode) == stat.S_IMODE(path.stat().st_mode) == 0o600
        published = json.loads(path.read_text())
        assert published == rpc(record, "info") == record.model_dump()
        assert published["sessions"][0]["description"] == "Review"
        before = path.stat().st_ino
        rpc(
            record,
            "tasks",
            session_id="child",
            request={"action": "refresh", "sessions": [child, info("parent", tmp_path)]},
        )
        assert path.stat().st_ino == before
        with pytest.raises(ValueError, match="Invalid endpoint credentials"):
            rpc(record.model_copy(update={"token": "bad"}), "info")
        with pytest.raises(ValueError, match="Session is offline"):
            rpc(record, "snapshot", session_id="missing")
        message_body = {"recipient": "child", "body": "hello", "sender_session_id": "parent", "from_parent": True}
        receipt = rpc(record, "deliver", message=message_body, expected_operation_id="op")
        request = receipt["request"]
        assert "token" not in request and "origin" not in request and request["expected_operation_id"] == "op"
        assert request["message"]["sender_session_id"] is None and "from_parent" not in request["message"]
        assert len(receipt["message_id"]) == 32
        with pytest.raises(ValueError, match="Unverified sender"):
            rpc(record, "deliver", message=message_body, origin={"endpoint": record.id, "token": record.token})
        with pytest.raises(ValueError, match="reserved"):
            rpc(record, "deliver", message={**message_body, "id": "task-result:forged"})
        with pytest.raises(ValueError, match="Recipient is offline"):
            rpc(record, "deliver", message={**message_body, "recipient": "absent"})
        with pytest.raises(ValueError, match="100000"):
            rpc(record, "deliver", message={**message_body, "body": "测" * 100001})
        rpc(
            record,
            "tasks",
            session_id="child",
            request={"action": "refresh", "sessions": [info("other", tmp_path, title="T")]},
        )
        assert path.stat().st_ino != before
        assert rpc(record, "info")["sessions"] == [{"name": None, "description": "T", **info("other", tmp_path)}]
    assert not sock.exists() and not path.exists()


def test_nonblocking_partial_frames_delayed_replies_and_large_writes(probe: Path, tmp_path: Path) -> None:
    with serve(probe, [info("a", tmp_path)]) as record, socket.socket(socket.AF_UNIX) as partial:
        partial.settimeout(5)
        partial.connect(record.socket_path)
        line = json.dumps({"method": "info", "token": record.token}).encode()
        partial.sendall(line[:10])
        assert rpc(record, "info")["id"] == record.id
        partial.sendall(line[10:] + b"\n")
        assert json.loads(partial.makefile("rb").readline())["result"]["id"] == record.id

        async def requests() -> None:
            held = asyncio.create_task(call_endpoint(record, "tasks", session_id="a", request={"action": "hold"}))
            await asyncio.sleep(0.03)
            assert not held.done()
            await call_endpoint(record, "tasks", session_id="a", request={"action": "release"})
            assert await asyncio.wait_for(held, 3) == {"released": True}

        asyncio.run(requests())
        payload = rpc(record, "tasks", session_id="a", request={"action": "large"})
        assert payload["output"] == "测试" * 250000
        assert rpc(record, "info") == record.model_dump()


def test_bidirectional_native_and_python_origins(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    alias = work / "alias"
    alias.symlink_to(work)
    other = work / "outside"
    other.mkdir()
    native = info("native", alias, name="blood")
    Session.create("native", work_dir=work).ensure_meta_exists()
    session = Session.create("python", work_dir=work)
    session.name = "legacy"
    session.ensure_meta_exists()
    actor = Mock(session_id=session.id)
    actor.get_agent.return_value.session = session
    actor.pending_requests_snapshot.return_value = []
    runtime = Mock()
    runtime.session_registry.list_session_actors.return_value = [actor]
    runtime.session_registry.get_session_actor.return_value = actor
    scheduler = Mock()
    scheduler.session_status.return_value = SessionStatus()
    scheduler.has_pending.return_value = False
    inbox: list[PeerMessage] = []

    async def deliver(peer: PeerMessage, _dir: Path, *, expected_operation_id: str | None = None) -> PeerReceipt:
        inbox.append(peer)
        return PeerReceipt(message_id=peer.id, target=peer.recipient)

    scheduler.deliver_peer = AsyncMock(side_effect=deliver)

    async def exercise(record: EndpointRecord) -> None:
        endpoint = PeerEndpoint(runtime, scheduler)
        await endpoint.start()
        try:
            found = await endpoint.list_peers("python", work)
            assert {peer.session_id for peer in found} == {"native", "child"}
            sent = await endpoint.send_peer("python", "blood", "from Python", "other")
            assert sent.accepted and sent.target == "native"
            last = (await call_endpoint(record, "snapshot", session_id="native"))["last"]
            assert (
                last
                == PeerMessage(
                    id=sent.message_id,
                    sender_session_id="python",
                    sender_label="legacy",
                    recipient="native",
                    body="from Python",
                    reply_to="other",
                ).model_dump()
            )
            with pytest.raises(ValueError, match="Parent identity requires"):
                await endpoint.send_peer("python", "child", "forged parent", None)
            origin = {"endpoint": endpoint.record.id, "token": endpoint.record.token}
            for recipient, sender_id in [("outside", "python"), ("native", "missing")]:
                with pytest.raises(ValueError, match="outside the reachable scope"):
                    await call_endpoint(
                        record,
                        "deliver",
                        origin=origin,
                        message={"recipient": recipient, "sender_session_id": sender_id, "body": "test"},
                    )
            with pytest.raises(ValueError, match="Unverified sender endpoint"):
                await call_endpoint(
                    record,
                    "deliver",
                    origin={**origin, "token": "wrong"},
                    message={"recipient": "native", "sender_session_id": "python", "body": "test"},
                )
            sender = info("sender", work, title="Native sender")
            found_native = await asyncio.to_thread(invoke, probe, "list", sessions=[sender], sender="sender")
            assert {peer["session_id"] for peer in found_native} == {"python", "native", "child"}
            for peer in found_native:
                assert "token" not in peer and "parent_session_id" not in peer
            receipt = await asyncio.to_thread(
                invoke,
                probe,
                "send",
                sessions=[sender],
                sender="sender",
                target="legacy",
                body="你好",
                reply_to="prev",
            )
            assert receipt == PeerReceipt(message_id=receipt["message_id"], target="python").model_dump()
            assert inbox[-1].sender_session_id == "sender"
            assert inbox[-1].sender_label == "Native sender" and inbox[-1].reply_to == "prev"
            assert inbox[-1].body == "你好"
            result = await asyncio.to_thread(
                query,
                probe,
                "deliver",
                target="legacy",
                sender="label",
                text="external",
                message_id="retry",
                reply_to="prev",
            )
            assert result == {"session_id": "python", **PeerReceipt(message_id="retry", target="python").model_dump()}
            assert inbox[-1].sender_session_id is None and inbox[-1].sender_label == "label"
            assert inbox[-1].id == "retry"
            assert (await asyncio.to_thread(query, probe, "snapshot", target="pYt", turns=1))["ok"]
            rows = await asyncio.to_thread(query, probe, "list", include_model_source=True)
            assert [row["id"] for row in rows] == ["native", "python"]
            assert all(row["online"] and "_model_source" not in row and "output" not in row for row in rows)
        finally:
            await endpoint.close()

    with serve(probe, [native, info("child", work, parent_session_id="python"), info("outside", other)]) as record:
        asyncio.run(asyncio.wait_for(exercise(record), 12))


def test_local_scope_targets_and_verified_message(probe: Path, tmp_path: Path) -> None:
    elsewhere = tmp_path / "private"
    elsewhere.mkdir()
    sessions = [
        info("root", elsewhere),
        info("me", tmp_path, name="name", parent_session_id="root"),
        info("sub", elsewhere, parent_session_id="me"),
        info("foo123", tmp_path, name="duplicate"),
        info("foo456", tmp_path, name="duplicate"),
        info("other", elsewhere),
    ]
    found = invoke(probe, "list", sessions=sessions, sender="me")
    assert [x["session_id"] for x in found] == ["root", "sub", "foo123", "foo456"]
    assert invoke(probe, "list", sessions=sessions, sender="spoof") == {"error": "Sender is not owned by this process"}
    for target in ("me", "foo", "other", "duplicate"):
        assert "ambiguous" in invoke(probe, "send", sessions=sessions, sender="me", target=target, body="hi")["error"]
    for target, recipient in [("roo", "root"), ("sub", "sub"), ("foo4", "foo456")]:
        result = invoke(probe, "send", sessions=sessions, sender="me", target=target, body="hello", reply_to="previous")
        assert result["local"]
        peer = PeerMessage.model_validate(result["message"])
        assert peer.sender_session_id == "me" and peer.sender_label == "name"
        assert peer.recipient == recipient and peer.reply_to == "previous"
    with serve(probe, [info("remote", tmp_path)]) as record:
        sent = invoke(probe, "send", sessions=sessions, sender="me", target="rem", body="native pair")
        assert sent["accepted"] and sent["target"] == "remote"
        last = rpc(record, "snapshot", session_id="remote")["last"]
        assert last["sender_session_id"] == "me" and last["body"] == "native pair"


def test_offline_targets_filters_sorting_snapshots_and_private_fields(probe: Path, tmp_path: Path) -> None:
    work = (tmp_path / "工作 space").resolve()
    work.mkdir()
    alias = tmp_path / "work"
    alias.symlink_to(work)
    other = (tmp_path / "other").resolve()
    other.mkdir()

    async def save_history() -> None:
        session = Session.create("ABC001", work_dir=work)
        session.name = "exact"
        session.group = "batch"
        session.model_config_name = "provider/model"
        session.runtime.active_turn = SessionActiveTurn(id="pending", started=True)
        session.append_history(
            [
                message.UserMessage(parts=message.text_parts_from_str("first")),
                message.AssistantMessage(parts=message.text_parts_from_str("reply1")),
                message.UserMessage(parts=message.text_parts_from_str("second")),
                message.AssistantMessage(parts=message.text_parts_from_str("reply2")),
            ]
        )
        await session.wait_for_flush()
        await close_default_store()

    asyncio.run(save_history())
    for index, (sid, directory, params) in enumerate(
        [
            ("ABC002", work, {"name": "same", "group": "batch", "model_name": "plain"}),
            ("ABC003", other, {"name": "same", "group": "batch"}),
            ("ABC004", work, {"archived": True}),
            ("ABC005", work, {"parent_session_id": "ABC001", "name": "kid"}),
            ("ABC006", work, {"name": "ABC002"}),
            ("deleted", work, {"deleted_at": 1}),
        ]
    ):
        item = Session.create(sid, work_dir=directory)
        item.ensure_meta_exists()
        path = item.paths(directory).meta_file(sid)
        raw = json.loads(path.read_text())
        raw.update(params, updated_at=index * 10 + 5, private_extension="hidden", error="unrelated metadata")
        path.write_text(json.dumps(raw))
    assert query(probe, "list") == []
    queries: list[dict[str, Any]] = [
        {},
        {"group": "batch", "dir_": str(alias), "include_model_source": True},
        {"states": ["idle"], "limit": 2},
        {"include_archived": True, "include_children": True},
        {"targets": ["kid", "exact"]},
        {"targets": ["ABC002"]},
        {"states": ["needs_you"]},
    ]
    for options in queries:
        actual = query(probe, "list", include_history=True, **options)
        expected = process_client.list_sessions(include_history=True, **options)
        assert actual == expected
        assert all("private_extension" not in row and "error" not in row for row in actual)
    snapshots: list[tuple[str, dict[str, Any]]] = [
        ("exact", {}),
        ("aBc001", {"turns": 1, "include_model_source": True}),
        ("exact", {"turns": 1, "transcript": True}),
        ("ABC002", {"include_model_source": True}),
    ]
    for target, options in snapshots:
        assert query(probe, "snapshot", target=target, **options) == process_client.get_session_snapshot(
            target, **options
        )
    assert query(probe, "snapshot", target="exact")["status"]["last_turn"]["reason"] == "process_exit"
    assert query(probe, "snapshot", target="same")["error"] == "ambiguous target 'same'"
    assert set(query(probe, "list", targets=["abc00"])["candidates"]) == {f"ABC{i:03d}" for i in range(1, 7)}
    assert query(probe, "list", targets=["ghost"])["error"] == "no session matches target 'ghost'"
    assert query(probe, "snapshot", target=" ")["error"] == "empty target"
    for op in ("deliver", "respond", "control", "interrupt", "stop-children", "tasks"):
        assert (
            query(probe, op, target="exact")["error"]
            == "Session ABC001 is offline; resume it explicitly with klaude -r"
        )


def test_headless_wire_contract_and_snapshot_fallback(probe: Path, tmp_path: Path) -> None:
    session = Session.create("owner", work_dir=tmp_path)
    session.name = "active"
    session.ensure_meta_exists()
    live = [info("owner", tmp_path, name="active")]
    with serve(probe, live, output="实时") as record:
        assert process_client.get_session_snapshot("active")["output"] == "实时"
        assert process_client.list_sessions() == query(probe, "list")
        receipt = process_client.send_message("active", text="from CLI", sender="cli", message_id="stable")
        assert receipt["request"]["message"]["sender_session_id"] is None
        assert receipt["session_id"] == "owner" and receipt["message_id"] == "stable"
        target = {"target": "active"}
        for op, params, extra in [
            (
                "respond",
                {"action": "option", "option": 2, "text": None},
                {"response": {"action": "option", "option": 2}},
            ),
            ("respond", {"action": "text", "text": "yes"}, {"response": {"action": "text", "text": "yes"}}),
            ("respond", {"action": "deny"}, {"response": {"action": "deny"}}),
            ("control", {"action": "resume"}, {"action": "resume"}),
            ("interrupt", {}, {}),
            ("stop-children", {}, {}),
            (
                "tasks",
                {"request": {"action": "wait", "wait_ms": 300000}},
                {"request": {"action": "wait", "wait_ms": 300000}},
            ),
        ]:
            assert query(probe, op, **target, **params) == {"method": op, "session_id": "owner", **extra}
        reserved = query(probe, "deliver", **target, message_id="task-result:reserved", text="no")
        assert "reserved" in reserved["error"]
        snapshot = query(probe, "snapshot", **target, turns=2, transcript=True, include_model_source=True)
        assert snapshot == process_client.get_session_snapshot("owner", turns=2, transcript=True)
        assert snapshot["turns"] == 2 and snapshot["transcript"] and "_model_source" not in snapshot
        assert "Invalid control action" in query(probe, "control", **target, action="bad")["error"]
        assert rpc(record, "info")["id"] == record.id
    with serve(probe, live, fail_snapshot=True):
        assert query(probe, "list") == []
        history = query(probe, "list", include_history=True, include_model_source=True)
        assert history == process_client.list_sessions(include_history=True, include_model_source=True)
        snapshot = query(probe, "snapshot", target="owner", include_model_source=True)
        assert snapshot == process_client.get_session_snapshot("owner", include_model_source=True)
        assert snapshot["_model_source"] == "api_id"
    root = endpoint_directory()
    stale = record.model_copy(update={"pid": 99999999})
    (root / "stale.json").write_text(stale.model_dump_json())
    (root / "broken.json").write_text("{")
    (root / "invalid.json").write_text('{"id":"invalid","sessions":[]}')
    assert query(probe, "list") == []
    assert "offline" in query(probe, "deliver", target="owner", text="hi")["error"]


def test_spawn_new_session_streams_cwd_and_fd_isolation(probe: Path, tmp_path: Path, isolated_home: Path) -> None:
    work = (tmp_path / "工作目录 with space").resolve()
    work.mkdir()
    payload = isolated_home / "payload.json"
    payload.write_text("{}")
    log = isolated_home / "worker.log"
    params = {"input": str(payload), "log": str(log), "cwd": str(work)}
    with payload.open("rb") as source:
        inherited = fcntl.fcntl(source, fcntl.F_DUPFD, 197)
        try:
            result = subprocess.run(
                [probe, "spawn"],
                input=json.dumps(params),
                capture_output=True,
                check=True,
                text=True,
                env={
                    "HOME": str(isolated_home),
                    "PATH": os.environ["PATH"],
                    "OSC7577_TOKEN": "test-only",
                    "KLAUDE_WORKER_TEST": "retained",
                    "KLAUDE_TEST_FD": str(inherited),
                },
                pass_fds=(inherited,),
                timeout=5,
            )
        finally:
            os.close(inherited)
    pid = int(result.stdout)
    assert pid > 0
    try:
        assert os.getsid(pid) == pid
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and (not log.exists() or "stderr\n" not in log.read_text()):
            time.sleep(0.01)
        assert stat.S_IMODE(log.stat().st_mode) == 0o600
        stdout, stderr = log.read_text().splitlines()
        assert stderr == "stderr"
        assert json.loads(stdout) == {
            "input": str(payload),
            "pid": pid,
            "cwd": str(work),
            "token": False,
            "extra": "retained",
            "eof": True,
            "inherited": False,
        }
        assert invoke(probe, "spawn", **params) < 0
        assert log.read_text().splitlines() == [stdout, stderr]
    finally:
        (isolated_home / "release").touch()
    assert invoke(probe, "spawn", **{**params, "log": str(isolated_home / "exit.log"), "wait": True})
    assert invoke(probe, "spawn", **{**params, "exe": "/missing-binary", "log": str(isolated_home / "missing.log")}) < 0
    assert (
        invoke(probe, "spawn", **{**params, "cwd": str(tmp_path / "missing"), "log": str(isolated_home / "bad.log")})
        < 0
    )


def test_locate_and_shutdown_gate(probe: Path, tmp_path: Path) -> None:
    with serve(probe, [info("live", tmp_path)], shutdown=True) as record:
        assert invoke(probe, "locate", id="live") is True
        assert invoke(probe, "locate", id="missing") is False
        rpc(record, "tasks", session_id="live", request={"action": "shutdown"})
        assert rpc(record, "info")["id"] == record.id
        with pytest.raises(ValueError, match="shutting down"):
            rpc(record, "deliver", message={"recipient": "live", "body": "shutdown"})
        assert rpc(record, "snapshot", session_id="live")["session_id"] == "live"


def test_unresponsive_origin_never_blocks_other_clients_or_lease_conflict(probe: Path, tmp_path: Path) -> None:
    with (
        serve(probe, [info("live", tmp_path)]) as record,
        tempfile.TemporaryDirectory(dir="/tmp") as root,
        socket.socket(socket.AF_UNIX) as listener,
        socket.socket(socket.AF_UNIX) as client,
    ):
        address = f"{root}/fake.sock"
        listener.bind(address)
        listener.listen()
        listener.settimeout(2)
        fake = EndpointRecord.model_validate(
            {
                "id": "slow",
                "pid": os.getpid(),
                "token": "test-only",
                "socket_path": address,
                "sessions": [info("sender", tmp_path)],
            }
        )
        (endpoint_directory() / "slow.json").write_text(fake.model_dump_json())
        client.settimeout(3)
        client.connect(record.socket_path)
        request = {
            "method": "deliver",
            "token": record.token,
            "message": {"sender_session_id": "sender", "recipient": "live", "body": "verify"},
            "origin": {"endpoint": fake.id, "token": fake.token},
        }
        client.sendall(json.dumps(request).encode() + b"\n")
        with listener.accept()[0] as verification:
            verification.settimeout(2)
            assert json.loads(verification.makefile("rb").readline()) == {"method": "info", "token": fake.token}
            assert rpc(record, "info") == record.model_dump()
            assert rpc(record, "snapshot", session_id="live")["last"] is None
            spoofed = fake.model_copy(update={"id": "wrong"})
            verification.sendall(json.dumps({"result": spoofed.model_dump()}).encode() + b"\n")
            assert json.loads(client.makefile("rb").readline())["error"] == "Unverified sender endpoint"
        start = time.monotonic()
        assert not invoke(probe, "locate", id="sender")
        assert time.monotonic() - start < 2
        with listener.accept()[0] as pending:
            assert json.loads(pending.makefile("rb").readline())["method"] == "locate-session"


def test_frame_limit_and_many_incomplete_clients(probe: Path, tmp_path: Path) -> None:
    with serve(probe, [info("live", tmp_path)]) as record:
        header = json.dumps({"method": "info", "token": record.token}).encode()

        def frame(extra: bytes) -> dict[str, Any]:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(record.socket_path)
                client.sendall(header)
                block = b" " * 1024**2
                for _ in range(63):
                    client.sendall(block)
                client.sendall(block[len(header) :] + extra + b"\n")
                return json.loads(client.makefile("rb").readline())

        assert frame(b"")["result"]["id"] == record.id
        assert frame(b" ")["error"] == "Peer frame is too large"
        with contextlib.ExitStack() as stack:
            for _ in range(24):
                partial = stack.enter_context(socket.socket(socket.AF_UNIX))
                partial.settimeout(3)
                partial.connect(record.socket_path)
                partial.sendall(header[:10])
            assert rpc(record, "info") == record.model_dump()
        assert rpc(record, "snapshot", session_id="live")["session_id"] == "live"


def test_fresh_home_and_publication_failure(probe: Path, tmp_path: Path) -> None:
    home = tmp_path / "fresh" / "home"

    def run() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [probe, "list"],
            env={"HOME": str(home), "PATH": os.environ["PATH"]},
            input=json.dumps({"sessions": [info("new", tmp_path)], "sender": "new"}),
            text=True,
            capture_output=True,
            timeout=5,
        )

    first = run()
    assert first.returncode == 0 and json.loads(first.stdout) == []
    registry = home / ".klaude/run/peers"
    assert registry.is_dir() and not list(registry.iterdir())
    registry.rename(registry.with_name("previous"))
    registry.write_text("blocked")
    second = run()
    assert second.returncode != 0 and "Cannot publish peer endpoint" in second.stderr
    assert registry.read_text() == "blocked"
    digest = hashlib.sha256(str(home).encode()).hexdigest()[:12]
    assert not list(Path(f"/tmp/klaude-{os.getuid()}-{digest}").glob("*.sock"))
