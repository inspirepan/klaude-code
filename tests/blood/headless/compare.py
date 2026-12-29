"""Run explicitly with uv run pytest tests/blood/headless/compare.py in a checkout with the Python reference."""

from __future__ import annotations

import asyncio
import copy
import inspect
import io
import json
import multiprocessing
import os
import signal
import socket
import subprocess
import termios
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from rich.text import Text
from typer.testing import CliRunner

from klaude_code.app.session_index import SessionTargetError
from klaude_code.cli import headless_cmd, process_client
from klaude_code.cli.main import app
from klaude_code.protocol import message
from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference, TaskResponse, TaskStatus
from klaude_code.session import Session
from klaude_code.session.store import close_default_store

ROOT = Path(__file__).resolve().parents[3]
OPS = {
    "spawn_process": "spawn",
    "list_sessions": "list",
    "get_session_snapshot": "snapshot",
    "send_message": "deliver",
    "interrupt_session": "interrupt",
    "respond_interaction": "respond",
    "control_session": "control",
    "stop_children": "stop-children",
    "manage_tasks": "tasks",
}


@pytest.fixture(scope="session")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if path := os.getenv("KLAUDE_HEADLESS_PROBE"):
        return Path(path).resolve(strict=True)
    stage = tmp_path_factory.mktemp("headless")
    binary = stage / "cli"
    subprocess.run(
        [
            ROOT / "scripts/blood-module",
            "--driver",
            Path(__file__).with_name("host.blood"),
            binary,
            "headless",
            "config",
        ],
        check=True,
        timeout=180,
    )
    return binary


def _env(home: Path) -> dict[str, str]:
    return {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "KLAUDE_ASSETS": str(ROOT / "src/klaude_code"),
        "KLAUDE_SESSION_ID": "untrusted",
    }


@pytest.fixture
def compare(probe: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    home = isolated_home

    def check(argv: list[str], *replies: Any, real_query: bool = False, stdin: str = "") -> None:
        expected: list[dict[str, Any]] = []
        calls = home / "calls"
        calls.write_text("")

        def wrap(original: Callable[..., Any], op: str) -> Callable[..., Any]:
            def query(*args: Any, **kwargs: Any) -> Any:
                params = inspect.signature(original).bind(*args, **kwargs)
                params.apply_defaults()
                data = dict(params.arguments)
                data.pop("expected_operation_id", None)
                if op == "spawn":
                    data = data["payload"]
                i = len(expected)
                expected.append({"op": op, "params": data})
                try:
                    reply = original(*args, **kwargs) if real_query else copy.deepcopy(replies[i])
                except (OSError, ValueError, TimeoutError) as exc:
                    reply = {"error": str(exc), "candidates": getattr(exc, "candidates", [])}
                (home / f"{i}.json").write_text(json.dumps(reply, ensure_ascii=False))
                if isinstance(reply, dict) and "error" in reply:
                    candidates = reply.get("candidates")
                    names = [str(item) for item in candidates] if isinstance(candidates, list) else None
                    raise SessionTargetError(str(reply["error"]), candidates=names)
                return reply

            return query

        with monkeypatch.context() as patch:
            for name, op in OPS.items():
                patch.setattr(process_client, name, wrap(getattr(process_client, name), op))
            patch.setattr(headless_cmd, "_read_piped_stdin", lambda **_: stdin.strip())
            patch.setenv("KLAUDE_SESSION_ID", "untrusted")
            reference = CliRunner().invoke(app, argv, prog_name="klaude")
        assert reference.exit_code in {0, 1, 2, 3, 124}, reference.exception
        if not real_query:
            assert len(expected) == len(replies), (reference.exception, reference.output)
        binaries = [probe]
        real = os.getenv("KLAUDE_HEADLESS_REAL") if real_query else None
        if real:
            binaries.append(Path(real).resolve(strict=True))
        for binary in binaries:
            actual = subprocess.run(
                [binary, *argv], input=stdin, capture_output=True, text=True, timeout=10, env=_env(home)
            )
            assert actual.returncode == reference.exit_code, (reference.exception, reference.output, actual)
            assert actual.stderr == reference.stderr
            if reference.stdout.startswith("{"):
                assert json.loads(actual.stdout) == json.loads(reference.stdout)
            else:
                assert actual.stdout == reference.stdout
        assert [json.loads(line) for line in calls.read_text().splitlines()] == expected

    return check


IDLE = {"id": "session-id", "state": "idle", "name": None, "status": {"category": "idle", "last_turn": None}}
WORK = {**IDLE, "state": "working", "status": {"category": "working", "execution": "waiting_agents"}}
ERROR = {**IDLE, "state": "needs_you", "status": {"attention": [{"kind": "error", "message": "failed"}]}}
ASK = {
    **IDLE,
    "state": "needs_you",
    "status": {"execution": "running", "attention": [{"kind": "needs_input"}]},
    "pending_request": {
        "prompt": "Which?",
        "type": "question",
        "options": [{"label": "A", "index": 1, "description": "first"}, {"label": "B", "index": 2}],
    },
}
RECEIPT = {"session_id": "session-id", "mode": "queued", "message_id": "test-msg", "accepted": True}
SPAWN = {"session_id": "session-id", "name": None}


@pytest.mark.parametrize(
    ("args", "replies"),
    [
        (["ps"], [[]]),
        (["ps", "--json"], [[IDLE]]),
        (["ps", "--limit=1_000", "--json"], [[IDLE]]),
        (["ps", "-n1_000", "--json"], [[IDLE]]),
        (["ps", "--dir", "~/a/../w", "-n1", "--state", "idle", "--state", "working", "--history"], [[IDLE]]),
        (
            ["ps", "a,b", " c,", "--tree", "--all", "--group=g", "--json"],
            [[{"id": "child", "parent_session_id": "session-id"}, IDLE]],
        ),
        (["brief", "s", "--json"], [ASK]),
        (["brief", "s"], [ASK]),
        (["brief", "s"], [{"error": "ambiguous target 's'", "candidates": ["s1", "s2"]}]),
        (["output", "a,b", "--transcript", "--turns", "2"], [ASK, {**ERROR, "output": "error report"}]),
        (["output", "--group", "g", "--json"], [[IDLE], IDLE]),
        (["output", "s", "--follow"], [{**IDLE, "output": "old"}]),
        (["output", "s", "--follow"], [ASK]),
        (
            ["output", "s", "--follow"],
            [WORK, {**WORK, "streaming_output": "你"}, {**WORK, "streaming_output": "你"}, {**IDLE, "output": "你好"}],
        ),
        (["output", "s", "--follow"], [{**WORK, "output": "old"}, {**ERROR, "output": "old"}]),
        (["wait", "s", "--quiet"], [[ASK]]),
        (["wait", "s", "--timeout", "0"], [[WORK]]),
        (["wait", "--group", "g", "--quiet", "--timeout=0"], [[WORK]]),
        (["wait", "--group", "g", "--any", "--json"], [[WORK, ASK, ERROR], IDLE, IDLE]),
        (["wait", "s"], [[WORK], [IDLE], {**IDLE, "output": "done"}]),
        (["run", "x", "--wait", "--json"], [SPAWN, [ASK], ASK]),
        (["run", "x", "--wait", "--timeout", "0"], [SPAWN, [WORK]]),
        (["run", " x "], [SPAWN]),
        (["run", "--timeout", " 1_0.5 ", "keep_1_0"], [SPAWN]),
        (["run", "-h"], []),
        (["run", "--help"], []),
        (["run"], []),
        (["run", "x", "--json"], [{**SPAWN, "status": {"execution": "queued"}}]),
        (["run", "x"], [{**SPAWN, "status": {"execution": "queued"}}]),
        (["run", "x", "--agent", "missing"], [{"error": "Unknown agent type: missing"}]),
        (["run", "--session", "s", "x", "--json"], [RECEIPT]),
        (["run", "--session", "s", "--wait", "x"], [RECEIPT, [ERROR], ERROR]),
        (["run", "x", "--name=test", "--wait", "--json"], [{**SPAWN, "name": "test"}, [IDLE], {"id": "session-id"}]),
        (["run", "--", "--help"], [SPAWN]),
        (
            ["send", "s", "hello", "world", "--from", "display", "--steer", "--message-id", "msg", "--reply-to=prev"],
            [RECEIPT],
        ),
        (["send", "s", "--", "--json", "hi"], [{**RECEIPT, "mode": "started"}]),
        (["send", "s", "x", "--wait", "--json"], [RECEIPT, [ERROR], IDLE]),
        (["send", "s", "x", "--wait", "--timeout=0"], [RECEIPT, [WORK]]),
        (["send", "s", "x", "--json"], [RECEIPT]),
        (["respond", "s", "--deny"], [{"request_id": "r", "response_status": "cancelled"}]),
        (["respond", "s", "--text", "", "--json"], [IDLE]),
        (["respond", "s", "--option", "2"], [IDLE]),
        (["respond", "s", "--option", "1", "--deny"], []),
        (["unpause", "s"], [IDLE]),
        (["dismiss", "s", "--json"], [ERROR]),
        (["stop", "s", "--children", "--json"], [IDLE]),
        (["stop", "s"], [{"session_id": "session-id"}]),
        (["interrupt", "s1,s2"], [{"session_id": "one", "was": "running"}, IDLE]),
        (["interrupt", "--all"], [[WORK, ERROR, ASK, IDLE], IDLE, IDLE]),
        (["interrupt", "--group=g"], [[ERROR, IDLE]]),
        (["wait"], []),
        (["output"], []),
        (["output", "--group", "missing"], [[]]),
        (["wait", "s"], [[]]),
        (["interrupt"], []),
        (["respond", "s"], []),
        (["send", "s", "  "], []),
    ],
)
def test_command(compare: Callable[..., None], args: list[str], replies: list[Any]) -> None:
    compare(args, *replies)


@pytest.mark.parametrize(
    "args",
    [
        ["ps", "--watch", "--json"],
        ["run", "prompt", "extra"],
        ["run", "-m"],
        ["run", "--model", "--wait", "prompt"],
        ["run", "--model=", "prompt"],
        ["run", "--timeout", "bad", "prompt"],
        ["output", "one,two", "--follow"],
        ["output", "one", "--follow", "--group", "g"],
        ["output", "one", "--follow", "--json"],
        ["output", "one", "--follow", "--turns", "2"],
        ["output", "one", "--follow", "--transcript"],
        ["brief", "one", "--max-chars", "0"],
        ["send", "one"],
        ["respond", "one", "--approve"],
        ["tasks", "wait", "one", "task", "--timeout", "-1"],
        ["tasks", "output", "one", "task", "--offset", "-1"],
        ["tasks", "output", "one", "task", "--limit", "1048577"],
        ["tasks", "list", "one", "--limit", "10"],
        ["interrupt", "one", "--children"],
        ["brief"],
        ["brief", "one", "two"],
        ["ps", "--limit", "bad"],
        ["ps", "--limit", "1__2"],
        ["ps", "--limit", "_12"],
        ["ps", "-n", "one"],
        ["ps", "--group"],
        ["ps", "--json=yes"],
        ["ps", "--histroy"],
        ["send"],
        ["send", "--from"],
        ["wait", "one", "--timeout", "xyz"],
        ["output", "one", "--turns", "many"],
        ["tasks"],
        ["tasks", "unknown"],
        ["tasks", "wait"],
        ["tasks", "wait", "owner"],
    ],
)
def test_usage(compare: Callable[..., None], args: list[str]) -> None:
    compare(args)


def test_run_prompt_and_options(compare: Callable[..., None]) -> None:
    prompt = "  Review this diff  "
    text = "\n 修复测试\r\n+new line\n"
    compare(["run"], SPAWN, stdin=text)
    compare(["run", "  "], stdin="  \n")
    compare(
        ["run", prompt, "-C", "~", "-msonnet", "--agent", "code-reviewer", "--name", "fix", "--group=batch"],
        SPAWN,
        stdin=text,
    )
    compare(["run", "--dir=.", "--model", "a", "--model=b", "--json", prompt], SPAWN)
    compare(["run", "--session", "s", "--json", "--", "--help"], RECEIPT, stdin=text)
    compare(["run", "--session", "s", "--wait", "--timeout=0"], RECEIPT, [WORK], stdin=text)
    compare(["run", "--session", "s", "--wait", "--json"], RECEIPT, [IDLE], IDLE, stdin=text)


def _spawn_fixture(home: Path) -> None:
    (home / "0.json").write_text(json.dumps(SPAWN))


def _spawned_prompt(home: Path) -> str:
    call = json.loads((home / "calls").read_text())
    assert call["op"] == "spawn"
    return call["params"]["prompt"]


@pytest.mark.parametrize("prompt", ["", "inspect"])
def test_run_delayed_pipe(probe: Path, isolated_home: Path, prompt: str) -> None:
    _spawn_fixture(isolated_home)
    argv = [probe, "run", *([prompt] if prompt else [])]
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_env(isolated_home)) as proc:
        time.sleep(0.1 if prompt else 1.1)
        assert proc.poll() is None
        stdout, _ = proc.communicate("  输入\n".encode(), timeout=3)
    assert stdout == b"session-id\n" and proc.returncode == 0
    assert _spawned_prompt(isolated_home) == ("inspect\n\n输入" if prompt else "输入")


def test_run_ignores_silent_inherited_pipe_after_one_second(probe: Path, isolated_home: Path) -> None:
    _spawn_fixture(isolated_home)
    start = time.monotonic()
    with subprocess.Popen(
        [probe, "run", "inspect"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=_env(isolated_home)
    ) as proc:
        try:
            assert proc.wait(timeout=4) == 0
            assert time.monotonic() - start >= 0.9
        finally:
            if proc.poll() is None:
                proc.kill()
    assert _spawned_prompt(isolated_home) == "inspect"


def test_run_redirected_file(probe: Path, isolated_home: Path) -> None:
    _spawn_fixture(isolated_home)
    source = isolated_home / "input.txt"
    source.write_bytes(b"  first\r\nsecond\r\n")
    with source.open("rb") as stream:
        subprocess.run([probe, "run", "inspect"], stdin=stream, env=_env(isolated_home), check=True, timeout=3)
    assert _spawned_prompt(isolated_home) == "inspect\n\nfirst\r\nsecond"


def test_run_ignores_non_pipe_stdin(probe: Path, isolated_home: Path) -> None:
    _spawn_fixture(isolated_home)
    reader, writer = socket.socketpair()
    with reader, writer:
        writer.sendall(b"not a prompt")
        writer.shutdown(socket.SHUT_WR)
        subprocess.run([probe, "run", "inspect"], stdin=reader.fileno(), env=_env(isolated_home), timeout=3, check=True)
    assert _spawned_prompt(isolated_home) == "inspect"


def test_run_wait_entry(probe: Path, isolated_home: Path) -> None:
    for i, reply in enumerate(([WORK], [IDLE], IDLE)):
        (isolated_home / f"{i}.json").write_text(json.dumps(reply))
    result = subprocess.run(
        [probe, "run-wait", "session-id", "-1", "--json"],
        env=_env(isolated_home),
        capture_output=True,
        check=True,
        timeout=5,
    )
    assert json.loads(result.stdout) == {**SPAWN, **IDLE}


def test_human_views(compare: Callable[..., None], isolated_home: Path) -> None:
    work = isolated_home / "code/project"
    row = {
        **ASK,
        "status": {
            "category": "needs_you",
            "execution": "running",
            "attention": [{"kind": "needs_input", "code": "question", "message": "private"}] * 2
            + [{"kind": "error", "code": "execution_failed"}, {"kind": "paused", "code": "user_paused"}],
            "owned": {"active_agents": 2, "active_shells": 1},
            "last_turn": {"id": "old", "result": "failed"},
        },
        "work_dir": str(work),
        "name": "fix-tests",
        "title": "修复测试 " * 20,
        "model": "model-xx",
        "activity": "Bash: uv run pytest " * 10,
        "agent_type": "finder",
        "background_agent_count": 2,
        "last_user_message": "检查问题",
        "todos": [{"content": "task", "status": s} for s in ("completed", "in_progress", "pending")],
        "current_tool_call": "Read: foo",
        "recent_tool_calls": [{"status": "success", "activity": "Bash: ls"}],
        "usage": {
            "input_tokens": 50,
            "cached_tokens": 15,
            "output_tokens": 25,
            "context_size": 25,
            "context_limit": 500,
        },
        "file_change_summary": {
            "edited_files": [str(work / "a.py"), str(work / "a.py"), str(isolated_home / "outside")],
            "created_files": [str(work / f"b{i}.py") for i in range(9)],
            "diff_lines_added": 10,
            "diff_lines_removed": 5,
        },
        "assistant_streaming": True,
        "last_assistant_message": "开始" + "测试🍎" * 200 + "最后",
        "recent_assistant_messages": ["old", "首" + "好" * 800 + "尾", "latest"],
    }
    compare(["ps"], [row, {**IDLE, "name": "\x1b[31mfix-tests\x1b[0m\nsecond line"}])
    for more in ([], ["--max-chars", "1800"], ["--max-chars", "500"], ["--max-chars", "500", "--full-last"]):
        compare(["brief", "s", *more], row)


def test_saved_history(compare: Callable[..., None], isolated_home: Path) -> None:
    work = isolated_home / "project"
    work.mkdir()
    session = Session.create(work_dir=work)
    session.name = "historical"
    session.model_config_name = "saved-raw-model"
    session.title = "输出对照"
    session.ensure_meta_exists()

    async def save() -> None:
        session.append_history(
            [
                message.UserMessage(parts=message.text_parts_from_str("question")),
                message.AssistantMessage(parts=message.text_parts_from_str("old")),
                message.UserMessage(parts=message.text_parts_from_str("follow-up")),
                message.AssistantMessage(
                    parts=[message.ThinkingTextPart(text="hidden"), message.TextPart(text="answer")]
                ),
            ]
        )
        await session.wait_for_flush()
        await close_default_store()

    asyncio.run(save())
    for argv in (
        ["ps", "--history", "--json"],
        ["brief", "historical"],
        ["brief", session.id[:8], "--json"],
        ["output", session.id, "--turns=1"],
        ["output", session.id, "--transcript", "--json"],
        ["wait", session.id, "--json"],
        ["send", session.id, "offline"],
        ["run", "--session", session.id, "offline"],
        ["run", "--agent", "missing", "prompt"],
        ["run", "-C", str(work / "missing"), "prompt"],
        ["ps", "bad-target", "--history"],
        ["wait", "--group", "absent"],
        ["output", "--group", "absent"],
    ):
        compare(argv, real_query=True)


@pytest.mark.skipif(not os.getenv("KLAUDE_HEADLESS_REAL"), reason="requires the CLI linked to peer and session")
def test_live_endpoint(compare: Callable[..., None], isolated_home: Path, tmp_path: Path) -> None:
    from tests.app.test_peer_endpoint import _worker

    binary = Path(os.environ["KLAUDE_HEADLESS_REAL"]).resolve(strict=True)

    def invoke(*argv: str) -> str:
        result = subprocess.run(
            [binary, *argv], capture_output=True, text=True, timeout=10, env=_env(isolated_home), check=True
        )
        return result.stdout

    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    worker = context.Process(target=_worker, args=(child, str(tmp_path), str(isolated_home), "alpha"))
    worker.start()
    child.close()
    try:
        assert parent.poll(15)
        sid = parent.recv()["sessions"][0]["session_id"]
        for argv in (
            ["ps", "--json"],
            ["brief", sid[:8]],
            ["brief", sid, "--json"],
            ["output", sid, "--transcript", "--json"],
            ["wait", sid, "--json", "--timeout=0"],
            ["tasks", "list", sid, "--json"],
            ["tasks", "output", sid, "absent"],
            ["respond", sid, "--deny"],
        ):
            compare(argv, real_query=True)
        receipt = json.loads(invoke("send", sid[:8], "你好", "--from", "integration", "--message-id", "m1", "--json"))
        assert receipt["mode"] == "queued" and receipt["message_id"] == "m1" and receipt["session_id"] == sid
        parent.send(("queue",))
        assert parent.poll(5) and "你好" in str(parent.recv())
        forwarded = json.loads(invoke("run", "--session", sid, "follow up", "--json"))
        assert forwarded["session_id"] == sid and forwarded["mode"] == "queued"
        parent.send(("queue",))
        assert parent.poll(5) and "follow up" in str(parent.recv())
        assert json.loads(invoke("stop", sid, "--children", "--json"))["session_id"] == sid
        parent.send(("run",))
        assert parent.poll(8) and parent.recv() is True
        compare(["wait", sid, "--timeout=0"], real_query=True)
        assert invoke("interrupt", sid).startswith(f"interrupted {sid[:8]}")
        for command in ("unpause", "dismiss"):
            assert json.loads(invoke(command, sid, "--json"))["session_id"] == sid
    finally:
        if worker.is_alive():
            parent.send(("stop",))
        parent.close()
        worker.join(7)
        if worker.is_alive():
            worker.terminate()
            worker.join(3)
    assert worker.exitcode == 0


@pytest.mark.skipif(not os.getenv("KLAUDE_HEADLESS_REAL"), reason="requires the CLI linked to peer and session")
def test_live_shell_task(compare: Callable[..., None], isolated_home: Path, tmp_path: Path) -> None:
    from tests.cli.test_process_runtime import _headless_worker

    binary = Path(os.environ["KLAUDE_HEADLESS_REAL"]).resolve(strict=True)
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe()
    worker = context.Process(target=_headless_worker, args=(child, str(tmp_path), True))
    worker.start()
    child.close()
    try:
        assert parent.poll(15)
        sid = parent.recv()["session_id"]

        def tasks(action: str, *args: str) -> list[dict[str, Any]]:
            result = subprocess.run(
                [binary, "tasks", action, sid, *args, "--json"],
                capture_output=True,
                env=_env(isolated_home),
                timeout=10,
                check=True,
            )
            return json.loads(result.stdout)["tasks"]

        deadline = time.monotonic() + 7
        while not (running := tasks("list")):
            assert time.monotonic() < deadline
            time.sleep(0.03)
        assert running[0]["status"] == "running"
        tid = running[0]["ref"]["task_id"]
        compare(["tasks", "list", sid, "--json"], real_query=True)
        compare(["tasks", "wait", sid, tid, "--timeout=0", "--json"], real_query=True)
        compare(["tasks", "output", sid, tid, "--limit=8", "--json"], real_query=True)
        assert tasks("list")[0]["status"] == "running"
        assert tasks("stop", tid)[0]["status"] in {"stopping", "stopped"}
        assert tasks("wait", tid, "--timeout=4")[0]["status"] == "stopped"
        compare(["tasks", "list", sid, "--json"], real_query=True)
    finally:
        parent.close()
        if worker.is_alive():
            worker.terminate()
        worker.join(10)
        if worker.is_alive():
            worker.kill()
            worker.join(5)
    assert worker.exitcode == 0


def _task(status: TaskStatus) -> dict[str, Any]:
    task = BackgroundTaskSnapshot(
        ref=TaskReference(kind="agent", owner_session_id="owner", task_id="id", run_id="r"),
        status=status,
        delivery_id="delivery",
        description="work",
        started_at=1.0,
    )
    return TaskResponse(
        tasks=[task], output="out\n", truncated=True, next_offset=4, output_unavailable=True
    ).model_dump()


@pytest.mark.parametrize("json_mode", [False, True])
def test_tasks(compare: Callable[..., None], json_mode: bool) -> None:
    suffix = ["--json"] if json_mode else []
    done = _task("completed")
    compare(["tasks", "list", "owner", *suffix], done)
    compare(["tasks", "stop", "owner", "id", *suffix], done)
    compare(["tasks", "output", "owner", "id", "--offset=7", "--limit", "25", *suffix], done)
    compare(["tasks", "output", "owner", "id", "--offset=1_000", "--limit", "65_536", *suffix], done)
    compare(["tasks", "wait", "owner", "id", "--timeout", "0", *suffix], _task("running"))
    compare(["tasks", "wait", "owner", "id", *suffix], _task("queued"), _task("stopping"), done)


def test_legacy_task_snapshot(compare: Callable[..., None]) -> None:
    task = {
        "ref": {"kind": "agent", "owner_session_id": "owner", "task_id": "id", "run_id": "run"},
        "status": "completed",
        "delivery_id": "d",
        "started_at": 1.0,
        "delivered": True,
        "result": {"text": "answer", "metadata": {"turn_count": 2}, "file_changes": [{"path": "file"}]},
        "activity": {
            "phase": "finished",
            "phase_started_at": 1.0,
            "last_event_at": 2.0,
            "last_tool": {"call_id": "t", "name": "Read", "summary": "read file", "started_at": 1.0},
        },
    }
    compare(["tasks", "list", "owner", "--json"], {"tasks": [task]})


@pytest.mark.parametrize("watch", [True, False])
def test_interrupt_live_views(probe: Path, isolated_home: Path, watch: bool) -> None:
    args = ["ps", "--watch"] if watch else ["output", "s", "--follow"]
    replies = [[WORK], [IDLE]] if watch else [WORK, {**WORK, "streaming_output": "部分输出"}]
    for i, reply in enumerate(replies):
        (isolated_home / f"{i}.json").write_text(json.dumps(reply))
    calls = isolated_home / "calls"
    with subprocess.Popen(
        [probe, *args], env=_env(isolated_home), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as proc:
        try:
            deadline = time.monotonic() + 5
            while not calls.exists() or len(calls.read_text().splitlines()) < 2:
                assert proc.poll() is None and time.monotonic() < deadline
                time.sleep(0.01)
            proc.send_signal(signal.SIGINT)
            stdout, stderr = proc.communicate(timeout=3)
        finally:
            if proc.poll() is None:
                proc.kill()
    assert proc.returncode == 0 and stderr == ""
    if watch:
        assert "Idle" in stdout and "Working" not in stdout and "\x1b" not in stdout
    else:
        assert stdout == "部分输出"


@pytest.mark.parametrize("width", [80, 100, 120])
def test_terminal_table(probe: Path, isolated_home: Path, width: int) -> None:
    row = {
        **WORK,
        "name": "fix-tests",
        "title": "修复测试 " * 20,
        "activity": "Bash: uv run pytest " * 10,
        "model": "test-model",
        "work_dir": str(isolated_home / "code/project"),
    }
    expected = io.StringIO()
    console = Console(file=expected, width=width, color_system=None)
    console.print(headless_cmd._build_ps_rich_table([row], None))
    (isolated_home / "0.json").write_text(json.dumps([row]))
    master, slave = os.openpty()
    try:
        termios.tcsetwinsize(slave, (24, width))
        env = {**_env(isolated_home), "TERM": "xterm-256color"}
        subprocess.run([probe, "ps"], stdout=slave, env=env, timeout=5, check=True)
        os.set_blocking(master, False)
        raw = os.read(master, 8192).decode()
    finally:
        os.close(slave)
        os.close(master)
    assert "\x1b[" in raw
    assert Text.from_ansi(raw.replace("\r\n", "\n")).plain.rstrip("\n") == expected.getvalue().rstrip("\n")


@pytest.mark.parametrize("bad_config", [False, True])
def test_model_sources(compare: Callable[..., None], isolated_home: Path, bad_config: bool) -> None:
    path = isolated_home / ".klaude/klaude-config.yaml"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(
        b"\xff"
        if bad_config
        else b"""provider_list:
  - provider_name: first
    provider_label: First
    protocol: openai
    model_list:
      - model_name: shared
        model_id: first-actual
        model_label: First Model
        supported_efforts: [high]
  - provider_name: second
    protocol: openai
    model_list:
      - model_name: other
        model_id: shared
        model_label: Second Model
"""
    )
    for model, source in (
        ("shared", "selector"),
        ("shared", "api_id"),
        ("shared", ""),
        ("shared:high@first", "selector"),
    ):
        row = {**IDLE, "model": model, "_model_source": source}
        compare(["brief", "s"], row)
        compare(["ps", "--history"], [row])
        compare(["brief", "s", "--json"], {**IDLE, "model": model})
