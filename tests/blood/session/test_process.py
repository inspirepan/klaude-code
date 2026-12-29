"""Exercise both CLIs with real process death, typed session reloads and an isolated model."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import signal
import stat
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from tests.blood.process.fixture import Cli, Handler, isolated, question, terminal
from tests.blood.tasks.native import build_probe

from klaude_code.app.peer_endpoint import EndpointRecord, call_endpoint
from klaude_code.session import Session


@pytest.fixture(scope="module", params=("python", "blood"))
def binary(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Path | None:
    return None if request.param == "python" else build_probe(tmp_path_factory, "cli")


@pytest.fixture
def cli(binary: Path | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Cli]:
    with isolated(tmp_path, binary) as client:
        monkeypatch.setenv("HOME", client.env["HOME"])
        monkeypatch.setattr(Path, "home", lambda: client.data.parent)
        config = client.data / "klaude-config.yaml"
        config.write_text(
            config.read_text().replace(
                "        model_id: local\n",
                "        model_id: local\n        cost: { input: 2, output: 4, cache_read: 0.5, currency: CNY }\n",
            )
        )
        yield client


def persisted(cli: Cli, sid: str) -> dict[str, Any]:
    return json.loads(Session.paths(cli.work).meta_file(sid).read_text())


def events(cli: Cli, sid: str) -> list[dict[str, Any]]:
    return [json.loads(line) for line in Session.paths(cli.work).events_file(sid).read_text().splitlines()]


def wait_for_screen(screen: bytearray, marker: bytes, start: int = 0) -> None:
    deadline = time.monotonic() + 8
    while screen.find(marker, start) == -1:
        assert time.monotonic() < deadline, screen[-1000:]
        time.sleep(0.02)


@contextlib.contextmanager
def read_only(path: Path) -> Iterator[None]:
    mode = stat.S_IMODE(path.stat().st_mode)
    path.chmod(mode & ~0o222)
    try:
        if os.access(path, os.W_OK):
            pytest.skip("This user can write to read-only paths")
        yield
    finally:
        path.chmod(mode)


def assert_empty_queue(session: Session, completed: str) -> None:
    assert session.runtime.completed_input_id == completed
    assert session.headless_queued_turn is None
    assert not session.steering_queue and not session.follow_up_queue


def queue_follow_ups(cli: Cli, ids: list[str]) -> str:
    sid = "3" * 32
    session = Session.create(sid, work_dir=cli.work)
    session.ensure_meta_exists()
    rows = [{"id": key, "input": {"text": key}, "enqueued_at": 1} for key in ids]
    meta = persisted(cli, sid)
    meta.update(
        model_config_name="local@fixture", spawn_kind="headless", follow_up_queue=rows[:1], pending_follow_ups=rows[1:]
    )
    Session.paths(cli.work).meta_file(sid).write_text(json.dumps(meta))
    return sid


def test_resumed_follow_ups_run_one_per_reply_under_the_same_turn(cli: Cli) -> None:
    ids = ["first-q", "second-q", "third-q"]
    sid = queue_follow_ups(cli, ids)
    steps = [cli.model.add(f"reply {i}", hold=True) for i in range(3)]
    with terminal(cli, sid):
        for i, step in enumerate(steps):
            request = step.wait()
            assert [key for key in ids if key in request] == ids[: i + 1]
            state = persisted(cli, sid)
            assert state["runtime"]["active_turn"] == {"id": "first-q", "started": True}
            assert [row["id"] for row in state.get("pending_follow_ups", [])] == ids[i + 1 :]
            step.release.set()
        cli.until(
            sid,
            lambda r: r["state"] == "idle" and persisted(cli, sid)["runtime"].get("completed_input_id") == "first-q",
        )
    cli.offline()
    restored = Session.load(sid, cli.work)
    assert_empty_queue(restored, "first-q")
    assert restored.runtime.last_turn and restored.runtime.last_turn.id == "first-q"
    assert restored.user_messages == ids
    assert sum(row["type"] == "TaskMetadataItem" for row in events(cli, sid)) == 1


def test_terminal_interrupt_defers_follow_up_until_next_reply(cli: Cli) -> None:
    sid = queue_follow_ups(cli, ["first-q", "later-q"])
    held = cli.model.add("discarded", hold=True)
    resumed = cli.model.add("resumed", hold=True)
    follow = cli.model.add("followed")
    with terminal(cli, sid) as (master, _):
        held.wait()
        cli.until(sid, lambda r: r["state"] == "working")
        os.write(master, b"\x03")
        stopped = cli.until(sid, lambda r: r["state"] == "idle")
        held.release.set()
        assert not stopped["pending"] and stopped["user_messages"] == ["first-q"]
        assert stopped["status"]["last_turn"]["result"] == "interrupted"
        assert not resumed.arrived.is_set()
        assert [row["id"] for row in persisted(cli, sid)["pending_follow_ups"]] == ["later-q"]
        os.write(master, b"resume-q\r")
        request = resumed.wait()
        assert "resume-q" in request and "later-q" not in request
        resumed.release.set()
        assert "later-q" in follow.wait()
        cli.until(sid, lambda r: r["state"] == "idle")
    cli.offline()
    restored = Session.load(sid, cli.work)
    assert_empty_queue(restored, "first-q")
    assert restored.user_messages == ["first-q", "resume-q", "later-q"]


@pytest.mark.parametrize("keys", [b"/stop\r", b"\x03", b"queued-test\r"], ids=["stop", "interrupt", "submit"])
def test_terminal_write_rejection_preserves_model_and_pending_input(cli: Cli, binary: Path | None, keys: bytes) -> None:
    sid = queue_follow_ups(cli, ["first-q"])
    held = cli.model.add("interrupted", hold=True)
    with terminal(cli, sid) as (master, screen):
        held.wait()
        cli.json("send", sid, "while active", "--message-id", "queued-q")
        before = persisted(cli, sid)
        start = len(screen)
        with read_only(Session.paths(cli.work).session_dir(sid)):
            os.write(master, keys)
            wait_for_screen(screen, b"Cannot save session" if binary else b"Permission denied", start)
            assert b"Stopped session tasks" not in screen[start:]
            assert cli.json("brief", sid)["status"]["execution"] == "running"
            assert persisted(cli, sid)["follow_up_queue"] == before["follow_up_queue"]
        if binary and keys == b"queued-test\r":
            # The rejected message is back in the editor. A single Enter retries it.
            os.write(master, b"\r")
            cli.until(sid, lambda _: len(persisted(cli, sid).get("follow_up_queue", [])) == 2)
            assert persisted(cli, sid)["follow_up_queue"][-1]["input"]["text"] == "queued-test"
            # Alt-Up must not take a queued input into the editor unless removal committed.
            attachment = cli.work / "draft.jpg"
            attachment.write_bytes(b"image")
            draft = "own draft [image draft.jpg]"
            with read_only(Session.paths(cli.work).session_dir(sid)):
                marker = len(screen)
                os.write(master, draft.encode() + b"\x1b[1;3A")
                wait_for_screen(screen, b"Cannot save session", marker)
                assert len(persisted(cli, sid)["follow_up_queue"]) == 2
            os.write(master, b"\r")
            cli.until(sid, lambda _: len(persisted(cli, sid).get("follow_up_queue", [])) == 3)
            restored = persisted(cli, sid)["follow_up_queue"][-1]["input"]
            assert restored["text"] == draft and restored["images"] == [str(attachment)]
        os.write(master, b"/stop\r")
        if binary:
            wait_for_screen(screen, b"Stopped session tasks", start)
        cli.until(sid, lambda row: row["status"]["execution"] == "none")
        assert not persisted(cli, sid).get("follow_up_queue")
        held.release.set()
    cli.offline()


@pytest.mark.parametrize("command", ["interrupt", "stop"])
def test_worker_interrupt_discards_pending_input_without_retracting(cli: Cli, command: str) -> None:
    held = cli.model.add("discarded", hold=True)
    sid = cli.start()
    held.wait()
    cli.json("send", sid, "queued while running", "--message-id", "peer-q")
    before = persisted(cli, sid)
    assert [row["id"] for row in before["follow_up_queue"]] == ["peer-q"]
    endpoint = EndpointRecord.model_validate(next(cli.records()))
    with read_only(Session.paths(cli.work).session_dir(sid)):
        if command == "stop":
            with pytest.raises(ValueError, match="Permission denied"):
                asyncio.run(call_endpoint(endpoint, "stop", session_id=sid))
        else:
            rejected = cli.run("interrupt", sid, code=1)
            assert "Permission denied" in rejected.stderr and not rejected.stdout
        # Python flags the queue for attention before cancellation commits. Inference still runs.
        assert cli.json("brief", sid)["status"]["execution"] == "running"
        for field in ("runtime", "headless_queued_turn", "follow_up_queue"):
            assert persisted(cli, sid)[field] == before[field]
    if command == "stop":
        asyncio.run(call_endpoint(endpoint, "stop", session_id=sid))
    else:
        cli.run("interrupt", sid)
    held.release.set()
    cli.offline()
    session = Session.load(sid, cli.work)
    assert_empty_queue(session, before["headless_queued_turn"]["id"])
    assert session.messages_count == 1 and session.user_messages == ["process-test"]
    assert session.runtime.control.paused and session.runtime.control.reason == "user_interrupt"
    assert session.runtime.last_turn is not None and session.runtime.last_turn.result == "interrupted"
    kinds = [row["type"] for row in events(cli, sid)]
    assert "InterruptEntry" in kinds and "RetractEntry" not in kinds


def test_rejected_send_can_retry_without_aborting_or_duplicating_input(cli: Cli) -> None:
    held = cli.model.add("first", hold=True)
    next_step = cli.model.add("accepted")
    sid = cli.start()
    held.wait()
    args = ("send", sid, "deliver once", "--message-id", "peer-retry")
    with read_only(Session.paths(cli.work).session_dir(sid)):
        for _ in range(2):
            rejected = cli.run(*args, "--json", code=1)
            assert "Permission denied" in rejected.stderr and not rejected.stdout
            assert not persisted(cli, sid).get("follow_up_queue")
    assert cli.json(*args)["accepted"]
    assert cli.json(*args)["accepted"]
    assert [r["id"] for r in persisted(cli, sid)["follow_up_queue"]] == ["peer-retry"]
    held.release.set()
    assert next_step.wait().count("deliver once") == 1
    cli.offline()
    users = [r["data"]["id"] for r in events(cli, sid) if r["type"] == "UserMessage"]
    assert len(users) == 2 and users[1] == "peer-retry"
    assert_empty_queue(Session.load(sid, cli.work), users[0])


@pytest.mark.parametrize("blocked", ["parent", "child", "tasks", "history"])
@pytest.mark.parametrize("command", ["stop", "tasks"])
def test_stop_children_preserves_parent_stream_and_can_retry(
    cli: Cli, binary: Path | None, blocked: str, command: str
) -> None:
    cli.model.add("Agent", type="finder", description="child work", prompt="child-task")
    child = cli.model.add("interrupted", child=True, hold=True)
    parent = cli.model.add("parent survived", hold=True)
    sid = cli.start()
    child.wait()
    parent.wait()
    cli.until(sid, lambda row: bool(row["title"]))
    [task] = cli.json("tasks", "list", sid)["tasks"]
    cid = task["ref"]["session_id"]
    args = ("stop", sid, "--children") if command == "stop" else ("tasks", "stop", sid, task["ref"]["task_id"])
    directory = Session.paths(cli.work).session_dir(cid if blocked == "child" else sid)
    # Both save task and child metadata. Blood also records the owner's usage.
    retry = bool(binary) or blocked in {"child", "tasks"}
    paths = {"tasks": directory / "background_tasks", "history": directory / "events.jsonl"}
    with read_only(paths.get(blocked, directory)):
        if retry:
            rejected = cli.run(*args, "--json", code=1)
            assert "Permission denied" in rejected.stderr and not rejected.stdout
            assert cli.json("brief", sid)["status"]["owned"]["active_agents"] == 1
            assert cli.json("brief", cid)["status"]["execution"] == "running"
        else:
            cli.json(*args)
    if retry:
        cli.json(*args)
    child.release.set()
    active = cli.until(sid, lambda r: not r["status"]["owned"]["active_agents"])
    assert active["status"]["execution"] == "running"
    parent.release.set()
    cli.offline()
    assert cli.json("brief", sid)["output"] == "parent survived"


@pytest.mark.parametrize("client", ["terminal", "respond"])
def test_rejected_response_retains_the_question_for_retry(cli: Cli, binary: Path | None, client: str) -> None:
    sid = queue_follow_ups(cli, ["ask me"])
    cli.model.add("AskUserQuestion", questions=question("Continue?"))
    next_step = cli.model.add("done", hold=True)
    with terminal(cli, sid) as (master, screen):
        waiting = cli.until(sid, lambda row: bool(row.get("pending_request")))
        args = ("respond", sid, "--option", "1")
        wait_for_screen(screen, b"Continue?")
        start = len(screen)
        with read_only(Session.paths(cli.work).session_dir(sid)):
            if client == "terminal":
                os.write(master, b"\r")
                if binary:
                    wait_for_screen(screen, b"Cannot save session", start)
                else:
                    next_step.wait()
            elif binary:
                rejected = cli.run(*args, "--json", code=1)
                assert "Permission denied" in rejected.stderr and not rejected.stdout
            else:
                cli.json(*args)
            if binary:
                assert cli.json("brief", sid)["pending_request"] == waiting["pending_request"]
                assert not next_step.arrived.is_set()
        if binary:
            if client == "terminal":
                os.write(master, b"\r")
            else:
                cli.json(*args)
        next_step.wait()
        assert next_step.messages[-1]["content"] == "Question: Continue?\nAnswer: Red: Warm"
        next_step.release.set()
        cli.until(sid, lambda row: row["state"] == "idle")
    cli.offline()
    assert sum(row["type"] == "ToolResultMessage" for row in events(cli, sid)) == 1


def test_title_write_failure_does_not_cancel_the_main_request(cli: Cli, binary: Path | None) -> None:
    ready = threading.Event()
    release = threading.Event()

    class DelayedTitle(Handler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if not json.loads(body).get("tools"):
                ready.set()
                assert release.wait(10)
            self.rfile = io.BytesIO(body)
            super().do_POST()

    cli.model.RequestHandlerClass = DelayedTitle
    held = cli.model.add("main response", hold=True)
    sid = cli.start()
    held.wait()
    assert ready.wait(8)
    with read_only(Session.paths(cli.work).session_dir(sid)):
        release.set()
        assert cli.until(sid, lambda r: bool(r["title"]))["state"] == "working"
        assert not persisted(cli, sid).get("title")
    held.release.set()
    cli.offline()
    assert cli.json("brief", sid)["output"] == "main response"
    assert persisted(cli, sid)["title"] == "进程 — 回归"
    if binary:
        assert (cli.data / f"run/spawn/{sid}.log").read_text().count("Cannot save session:") == 1


def test_unwritable_history_still_fails_the_worker(cli: Cli) -> None:
    held = cli.model.add("unsaved response", hold=True)
    sid = cli.start()
    held.wait()
    cli.until(sid, lambda r: bool(r["title"]))
    with read_only(Session.paths(cli.work).events_file(sid)):
        held.release.set()
        cli.offline()
    assert not any(row["type"] == "AssistantMessage" for row in events(cli, sid))
    assert "Permission denied" in (cli.data / f"run/spawn/{sid}.log").read_text()
    assert cli.json("brief", sid)["state"] == "needs_you"


def test_dismiss_rejects_unwritable_metadata_and_retries(cli: Cli, binary: Path | None) -> None:
    session = Session.create("4" * 32, work_dir=cli.work)
    session.ensure_meta_exists()
    sid = session.id
    meta = persisted(cli, sid)
    error = {"code": "execution_failed", "message": "simulated"}
    meta.update(model_config_name="local@fixture", runtime={"error": error})
    Session.paths(cli.work).meta_file(sid).write_text(json.dumps(meta))
    with terminal(cli, sid):
        cli.until(sid, lambda r: r["state"] == "needs_you")
        with read_only(Session.paths(cli.work).session_dir(sid)):
            rejected = cli.run("dismiss", sid, "--json", code=1)
            assert "Permission denied" in rejected.stderr and not rejected.stdout
            assert persisted(cli, sid)["runtime"]["error"] == error
            # Python clears the in-memory error too early, making its retry a no-op.
            if binary:
                assert cli.json("brief", sid)["state"] == "needs_you"
        assert cli.json("dismiss", sid)["state"] == "idle"
        if binary:
            assert not persisted(cli, sid)["runtime"].get("error")
    cli.offline()


def crash_worker(cli: Cli, sid: str) -> None:
    [record] = [r for r in cli.records() if any(s["session_id"] == sid for s in r["sessions"])]
    pid = record["pid"]
    assert pid in cli.workers
    command = subprocess.run(
        ["/bin/ps", "-ww", "-p", str(pid), "-o", "command="],
        env=cli.env,
        capture_output=True,
        text=True,
        check=True,
        timeout=5,
    ).stdout
    assert str(cli.data / "run/spawn") + "/" in command
    assert "__worker" in command or "klaude_code.cli.process_worker" in command
    os.kill(pid, signal.SIGKILL)
    # Quarantine only the dead fixture's discovery files, leaving all session data untouched.
    (cli.peers / f"{record['id']}.json").rename(cli.data / "stale.json")
    Path(record["socket_path"]).rename(cli.data / "stale.sock")
    cli.offline()


def test_crash_requires_unpause_and_acknowledges_each_input_once(cli: Cli) -> None:
    slow = cli.model.add("abandoned", hold=True)
    sid = cli.start()
    slow.wait()
    cli.json("send", sid, "private followup", "--message-id", "peer-x")
    before = persisted(cli, sid)
    turn = before["headless_queued_turn"]["id"]
    assert before["runtime"]["active_turn"] == {"id": turn, "started": True}
    assert [row["id"] for row in before["follow_up_queue"]] == ["peer-x"]
    crash_worker(cli, sid)
    slow.release.set()
    assert cli.json("brief", sid)["status"]["last_turn"]["reason"] == "process_exit"

    resumed = cli.model.add("resumed", hold=True)
    with terminal(cli, sid):
        brief = cli.until(sid, lambda r: r["state"] == "needs_you")
        assert brief["status"]["continuation"] == {
            "automatic": False,
            "triggers": ["queue"],
            "blocked_by": ["process_restart"],
        }
        assert brief["status"]["last_turn"]["reason"] == "process_restart"
        assert not resumed.arrived.is_set()
        with read_only(Session.paths(cli.work).session_dir(sid)):
            rejected = cli.run("unpause", sid, "--json", code=1)
            assert "Permission denied" in rejected.stderr and not rejected.stdout
            assert not resumed.arrived.is_set()
            assert persisted(cli, sid)["headless_queued_turn"]["id"] == turn
        cli.json("unpause", sid)
        request = resumed.wait()
        assert request.count("process-test") == request.count("private followup") == 1
        assert persisted(cli, sid)["headless_queued_turn"]["id"] == turn
        resumed.release.set()
        cli.until(sid, lambda r: r["state"] == "idle" and not persisted(cli, sid).get("headless_queued_turn"))
    cli.offline()
    session = Session.load(sid, cli.work)
    assert_empty_queue(session, turn)
    assert session.user_messages == ["process-test"] and session.messages_count == 3
    assert [row["data"]["id"] for row in events(cli, sid) if row["type"] == "UserMessage"] == [turn, "peer-x"]
    usage = session.last_request_usage
    assert usage and (usage.input_tokens, usage.output_tokens, usage.currency) == (120, 24, "CNY")
    assert usage.total_cost == pytest.approx(0.000336)
    assert cli.json("brief", sid)["usage"]["total_cost"] == pytest.approx(0.000336)


def test_terminal_retract_preserves_worker_receipt_and_resets_usage(cli: Cli) -> None:
    first = cli.model.add("finished")
    sid = cli.start()
    first.wait()
    cli.offline()
    completed = persisted(cli, sid)["runtime"]["completed_input_id"]
    held = cli.model.add("discarded", hold=True)
    with terminal(cli, sid) as (master, screen):
        deadline = time.monotonic() + 8
        while b"enter to send" not in screen:
            assert time.monotonic() < deadline, screen[-800:]
            time.sleep(0.025)
        assert cli.json("brief", sid)["usage"]["total_cost"] == pytest.approx(0.000336)
        os.write(master, b"retract-me\r")
        held.wait()
        cli.until(sid, lambda r: r["state"] == "working")
        os.write(master, b"\x03")
        cli.until(sid, lambda r: r["state"] == "idle" and r["usage"] is None and "retract-me" not in r["user_messages"])
        held.release.set()
    cli.offline()
    session = Session.load(sid, cli.work)
    assert_empty_queue(session, completed)
    assert not session.runtime.control.paused and session.last_request_usage is None
    assert session.messages_count == 2 and session.user_messages == ["process-test"]
    rows = events(cli, sid)
    [marker] = [row["data"] for row in rows if row["type"] == "RetractEntry"]
    original = rows[marker["retracted_line"]]
    assert marker["created_at"] and marker["retracted_text"] == "retract-me"
    assert original["type"] == "UserMessage" and original["data"]["parts"][0]["text"] == "retract-me"
    assert [row["data"]["show_notice"] for row in rows if row["type"] == "InterruptEntry"] == [False]
