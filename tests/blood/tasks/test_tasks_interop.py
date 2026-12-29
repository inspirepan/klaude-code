"""Cross-check native background tasks against the Python scheduler on disk."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from itertools import product
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from tests.blood.tasks.native import OWNER, build_probe, git, invoke

from klaude_code.agent.runtime.task_manager import TaskManager, update_agent_activity
from klaude_code.protocol import events, message
from klaude_code.protocol.background_task import (
    BackgroundTaskSnapshot,
    TaskRequest,
    TaskResponse,
    format_task_response,
)
from klaude_code.protocol.models import TaskFileChange, TaskMetadata, TaskMetadataItem, Usage
from klaude_code.protocol.shell_task import ShellTaskSnapshot
from klaude_code.protocol.sub_agent import SubAgentResult
from klaude_code.session import Session
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.manage_tasks_tool import ManageTasksTool
from klaude_code.tool.shell.task_manager import ShellTaskManager


@pytest.fixture(scope="module")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_probe(tmp_path_factory)


def task_manager() -> TaskManager:
    return TaskManager(None, AsyncMock(), AsyncMock())


@pytest.mark.parametrize("length", [0, 1500, 1501, 7100])
def test_python_snapshots_native_task_control_and_delivery(probe: Path, tmp_path: Path, length: int) -> None:
    work = tmp_path.resolve()
    report = ("甲乙𠮷丁" * length)[:length]

    async def run(_: str, started: Callable[[str, str], Awaitable[None]], _work: Path) -> SubAgentResult:
        await started("child", "op")
        return SubAgentResult(
            task_result=report,
            session_id="child",
            task_metadata=TaskMetadata(model_name="test", step_count=1, usage=Usage(input_tokens=17, output_tokens=8)),
            file_changes=[TaskFileChange(path="a.py", added=2, removed=1, edited=True)],
        )

    async def compare() -> None:
        manager = task_manager()
        try:
            task = await manager.start_agent(
                OWNER, work, "inspect", run, agent_type="finder", parent_tool_batch_id="batch"
            )
            tid = task.ref.task_id
            await manager.manage(OWNER, work, TaskRequest(action="wait", task_id=tid))
            requests = [
                TaskRequest(action="list"),
                TaskRequest(action="list", status="failed", limit=1),
                TaskRequest(action="output", task_id=tid, view="status"),
                TaskRequest(action="output", task_id=tid, offset=0, limit=4),
                TaskRequest(action="output", task_id=tid, offset=2, limit=7),
                TaskRequest(action="output", task_id=tid, offset=50000),
                TaskRequest(action="wait", task_id=tid, wait_ms=0),
            ]
            state = invoke(probe, work, requests=[request.model_dump(mode="json") for request in requests])
            assert state["durable"] is True
            assert state["writes"] == 0
            context = ToolContext(
                file_tracker={},
                todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda _: None),
                session_id=OWNER,
                work_dir=work,
                task_control=manager,
            )
            for request, row in zip(requests, state["responses"], strict=True):
                response = await manager.manage(OWNER, work, request)
                assert row["wire"] == response.model_dump(mode="json")
                tool = await ManageTasksTool.call(request.model_dump_json(), context)
                native = message.ToolResultMessage.model_validate(row["tool"])
                assert native.output_text == tool.output_text
                assert native.ui_extra == tool.ui_extra
                assert native.task_delivery_id == tool.task_delivery_id
                assert native.task_result_page == tool.task_result_page
            receipt = await manager.completion_receipt(OWNER, work, tid)
            [entry] = state["reports"]
            incoming = message.UserMessage.model_validate(entry)
            assert incoming.id == task.delivery_id and incoming.source == "task_completion"
            assert incoming.task_response == receipt
            assert message.join_text_parts(incoming.parts) == format_task_response(
                receipt, completion_report=True, compact=True
            )
            [account] = state["accounting"]
            metadata = TaskMetadataItem.model_validate(account["data"])
            assert metadata.background_task_id == tid
            assert metadata.sub_agent_task_metadata[0].usage is not None
            assert metadata.sub_agent_task_metadata[0].usage.input_tokens == 17
            assert state["meta"]["file_change_summary"]["diff_lines_added"] == 2
            records = [account, {"type": "UserMessage", "data": entry}]
            acknowledged = invoke(probe, work, events=records, meta=state["meta"])
            assert acknowledged["accounting"] == [] and acknowledged["reports"] == []
            assert acknowledged["writes"] == 1
            again = invoke(probe, work, events=records, meta=state["meta"])
            assert again["writes"] == 0 and again["durable"] is False
            restored = task_manager()
            try:
                [record] = await restored.list_tasks(OWNER, work)
                assert record.notification_delivered and record.result_read == (length <= 1500)
            finally:
                await restored.aclose()
        finally:
            await manager.aclose()

    asyncio.run(compare())


def test_native_snapshot_python_reader_and_partial_receipts(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    task = invoke(
        probe,
        work,
        action="create",
        result={"text": "甲乙丙丁戊"},
        status="completed",
        batch={"parent_tool_batch_id": "batch", "parent_tool_batch_index": 1, "parent_tool_batch_size": 2},
    )
    assert BackgroundTaskSnapshot.model_validate(task).ref.owner_session_id == OWNER
    tid = task["ref"]["task_id"]
    delivery = task["delivery_id"]

    async def read() -> None:
        manager = task_manager()
        try:
            [snapshot] = await manager.list_tasks(OWNER, work)
            assert snapshot.parent_tool_batch_index == 1 and snapshot.ref.session_id == "child"
            response = await manager.manage(OWNER, work, TaskRequest(action="output", task_id=tid))
            assert response.output == "甲乙丙丁戊" and response.delivery_id == delivery
            assert not await manager.acknowledge(
                OWNER, delivery, notification_delivered=True, result_read=False, read_ranges=[(0, 6), (12, 15)]
            )
        finally:
            await manager.aclose()

    asyncio.run(read())
    [response] = invoke(probe, work, requests=[{"action": "output", "task_id": tid, "offset": 6, "limit": 4}])[
        "responses"
    ]
    tool = message.ToolResultMessage.model_validate(response["tool"])
    assert tool.task_result_page is not None and tool.task_result_page.end == 12
    final = invoke(
        probe, work, events=[{"type": "ToolResultMessage", "data": tool.model_dump(mode="json", exclude_none=True)}]
    )
    [stored] = final["tasks"]
    assert stored["result_read"] is True and stored["result_read_ranges"] == []
    assert final["writes"] == 1 and not final["reports"]


def test_restart_skips_foreign_and_malformed_records_and_never_relaunches(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    task = invoke(probe, work, action="create", status="running")
    tid = task["ref"]["task_id"]
    directory = Session.paths(work).session_dir(OWNER) / "background_tasks"
    original = directory / f"{tid}.json"
    task.pop("parent_tool_batch_id")
    task.pop("parent_tool_batch_index")
    task.pop("parent_tool_batch_size")
    original.write_text(json.dumps(task))
    for digit, owner in (("1", OWNER), ("2", "other"), ("3", "other")):
        copied = {**task, "ref": {**task["ref"], "owner_session_id": owner, "task_id": digit * 32}}
        path = directory / f"{digit * 32}.json"
        if digit == "1":
            target = work / "external.json"
            target.write_text(json.dumps(copied))
            path.symlink_to(target)
        elif digit == "2":
            path.write_text(json.dumps(copied))
        else:
            path.write_text("{")
    first = invoke(probe, work)
    [record] = first["tasks"]
    assert record["ref"]["task_id"] == tid
    assert record["status"] == "lost" and record["result"]["error"] is True
    assert record["parent_tool_batch_id"] is None
    assert json.loads(original.read_text()) == record
    assert invoke(probe, work)["tasks"] == [record]
    assert json.loads((work / "external.json").read_text())["status"] == "running"


def test_shell_snapshots_retain_references_and_diagnostics(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    shells = [
        ShellTaskSnapshot.model_validate(
            {
                "task_id": f"{i:032x}",
                "session_id": OWNER,
                "command": "example-command",
                "description": "task",
                "work_dir": str(work),
                "status": status,
                "background": True,
                "started_at": 100,
                "ended_at": None if status in {"running", "stopping"} else 112,
                "exit_code": 1 if status == "failed" else None,
                "reason": "command failed" if status == "failed" else None,
                "output_expired": status == "lost",
                "output_path": str(work / f"{i:032x}.log"),
                "pid": 1234,
            }
        )
        for i, status in enumerate(
            ("running", "stopping", "completed", "failed", "stopped", "timed_out", "lost"), start=1
        )
    ]

    async def compare() -> None:
        manager = task_manager()
        try:
            for snapshot in shells:
                await manager.record_shell(snapshot, work)
            result = await manager.manage(OWNER, work, TaskRequest(action="list"))
            native = invoke(probe, work, action="shell", shells=[s.model_dump(mode="json") for s in shells])
            assert native == result.model_dump(mode="json")
            restored = invoke(probe, work, requests=[{"action": "list"}])
            [listed] = restored["responses"]
            assert not restored["durable"]
            assert {t["ref"]["task_id"]: t for t in listed["wire"]["tasks"]} == {
                t["ref"]["task_id"]: t for t in native["tasks"]
            }
            assert "Reason: command failed" in listed["tool"]["output_text"]
            assert "Exit code: 1" in listed["tool"]["output_text"]
        finally:
            await manager.aclose()

    asyncio.run(compare())


@pytest.mark.parametrize("mode", ["short", "summary", "truncated", "failed", "missing"])
def test_real_shell_log_task_page_and_completion(probe: Path, tmp_path: Path, mode: str) -> None:
    work = tmp_path.resolve()
    command = {
        "short": r"printf '\033[32m你好\033[0m\n'",
        "summary": "printf '%01501d' 1",
        "truncated": "printf '%07100d' 1",
        "failed": "printf 'diagnostic' >&2; exit 2",
        "missing": "printf 'unavailable'",
    }[mode]

    async def compare() -> None:
        shell = ShellTaskManager()
        manager = TaskManager(shell, AsyncMock(), AsyncMock())
        try:
            first = await shell.start(
                session_id=OWNER,
                work_dir=work,
                command=command,
                description="native task parity",
                timeout_ms=5000,
                env={"HOME": str(Path.home()), "PATH": os.environ["PATH"]},
                background=True,
            )
            tid = first.task_id
            completed = await shell.wait_task(OWNER, tid)
            assert completed.status == ("failed" if mode == "failed" else "completed")
            if mode == "missing":
                Path(completed.output_path).rename(work / "moved.log")
            request = TaskRequest(action="wait", task_id=tid, limit=6)
            native = invoke(
                probe,
                work,
                action="shell_result",
                shell=completed.model_dump(mode="json"),
                request=request.model_dump(mode="json"),
            )
            reference = await manager.manage(OWNER, work, request)
            assert native["wire"] == reference.model_dump(mode="json")
            assert native["pending"] == len(await manager.pending_results(OWNER, work))
            tool = message.ToolResultMessage.model_validate(native["tool"])
            assert tool.output_text == format_task_response(reference)
            assert tool.task_delivery_id == reference.delivery_id
            assert tool.task_result_page is None
            if mode == "missing":
                assert native["report"] is None and native["read"] is None
                assert reference.output_unavailable
                return
            assert native["read"] == {"offset": 0, "limit": 6000, "task_id": tid}
            receipt = await manager.completion_receipt(OWNER, work, tid)
            received = message.UserMessage.model_validate(native["report"])
            assert received.task_response == receipt
            assert received.source == "task_completion" and received.id == f"task-result:{tid}"
            assert message.join_text_parts(received.parts) == format_task_response(
                receipt, completion_report=True, compact=True
            )
        finally:
            await manager.aclose()
            await shell.aclose()

    asyncio.run(compare())


def test_live_activity_and_compact_or_full_reports(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    task = invoke(probe, work, action="create", status="running")
    sequence: list[events.Event] = [
        events.StepStartEvent(session_id="child"),
        events.ThinkingDeltaEvent(session_id="child", response_id="r", content="private thoughts"),
        events.ThinkingEndEvent(session_id="child", response_id="r"),
        events.AssistantTextStartEvent(session_id="child", response_id="r"),
        events.ToolCallEvent(
            session_id="child",
            response_id="r",
            tool_name="Read",
            tool_call_id="a",
            arguments=json.dumps(
                {"file_path": "文件", "offset": 2, "include": ["abc"], "flag": False}, ensure_ascii=False
            ),
        ),
        events.ToolCallEvent(
            session_id="child",
            response_id="r",
            tool_name="Bash",
            tool_call_id="b",
            arguments=json.dumps({"command": "rg  styles\n src"}),
        ),
        events.ToolResultEvent(
            session_id="child",
            response_id="r",
            tool_name="Bash",
            tool_call_id="b",
            status="error",
            result="error details " + "错" * 700,
            is_last_in_step=False,
        ),
        events.ResponseCompleteEvent(session_id="child", response_id="r", content="still working"),
        events.TaskFinishEvent(session_id="child", task_result="done"),
    ]
    activity = None
    history: list[dict[str, Any]] = []
    expected: list[dict[str, Any]] = []
    for i, event in enumerate(sequence):
        instant = 100.25 + i * 0.25
        with patch("klaude_code.agent.runtime.task_manager.time.time", return_value=instant):
            activity = update_agent_activity(activity, event)
        assert activity is not None
        history.append({"type": type(event).__name__, "data": event.model_dump(mode="json"), "now": instant})
        expected.append(activity.model_dump(mode="json"))
    assert invoke(probe, work, action="activity", task=task, events=history) == expected
    task.update(activity=expected[-2], started_at=99.75)
    cases: list[dict[str, Any]] = []
    texts: list[str] = []
    variations = product(
        (False, True), (False, True), (False, True), ("none", "response", "task"), ("running", "completed")
    )
    for compact, completion, truncated, unavailable, status in variations:
        row = {**task, "output_unavailable": unavailable == "task", "status": status}
        if status == "completed":
            row.update(
                ended_at=103.25,
                result={
                    "text": "",
                    "summary": "摘" * 800,
                    "worktree": {
                        "worktree_path": "/tmp/tree",
                        "base_commit": "abc",
                        "git_status": "",
                        "cleanup_error": "busy",
                    },
                },
            )
        response = TaskResponse(
            tasks=[BackgroundTaskSnapshot.model_validate(row)],
            output="report" if unavailable == "none" else "",
            output_unavailable=unavailable == "response",
            truncated=truncated,
            next_offset=11,
            interrupted_wait=status == "running",
        )
        with patch("klaude_code.protocol.background_task.time.time", return_value=104.25):
            texts.append(format_task_response(response, completion_report=completion, compact=compact))
        cases.append(
            {"response": response.model_dump(mode="json"), "now": 104.25, "completion": completion, "compact": compact}
        )
    actual = invoke(probe, work, action="render", cases=cases)
    for native, reference in zip(actual, texts, strict=True):
        assert native == reference
        assert "private thoughts" not in native and "owner_session_id" not in native


@pytest.mark.parametrize(
    "mode",
    [
        "clean",
        "dirty",
        "ignored",
        "commit",
        "non-git",
        "empty",
        "failed-hook",
        "untracked",
        "fallback",
        "long",
        "locked",
        "preexisting",
        "external",
    ],
)
def test_isolated_checkout_retains_edits_and_child_commits(probe: Path, tmp_path: Path, mode: str) -> None:
    root = (tmp_path / "isolated repo").resolve()
    work = root / "nested"
    work.mkdir(parents=True)
    request: dict[str, Any] = {"action": "checkout", "task_id": "1" * 32, "work_dir": str(work)}
    if mode == "non-git":
        assert "requires a Git repository" in invoke(probe, work, **request)["error"]
        return
    git(root, "init", "--quiet")
    if mode == "empty":
        assert "existing Git commit at HEAD" in invoke(probe, work, **request)["error"]
        return
    file = work / "tracked.txt"
    if mode == "external":
        work.rename(tmp_path / "external")
        work.symlink_to(tmp_path / "external", target_is_directory=True)
    else:
        file.write_text("base")
    (root / ".gitignore").write_text("build/\n")
    git(root, "add", ".")
    base = git(root, "commit-tree", git(root, "write-tree"), "-m", "base")
    git(root, "update-ref", "HEAD", base)
    if mode == "external":
        work.rename(tmp_path / "stored-link")
        work.mkdir()
    file.write_text("unsaved parent")
    if mode == "failed-hook":
        hooks = tmp_path / "hooks"
        hooks.mkdir()
        hook = hooks / "post-checkout"
        hook.write_text("#!/bin/sh\nexit 1\n")
        hook.chmod(0o755)
        git(root, "config", "core.hooksPath", str(hooks))
    if mode == "untracked":
        folder = root / "new"
        folder.mkdir()
        request["work_dir"] = str(folder)
    if mode == "fallback":
        request["home"] = str(root)
    storage = Path.home() / ".klaude" / "worktrees" / OWNER
    if mode == "preexisting":
        existing = storage / request["task_id"]
        existing.mkdir(parents=True)
        sentinel = existing / "owned"
        sentinel.write_text("prior work")
        assert "already exists" in invoke(probe, work, **request)["error"]
        assert sentinel.read_text() == "prior work"
        return
    checkout = invoke(probe, work, **request)
    errors = {
        "failed-hook": "git worktree failed",
        "untracked": "does not exist at Git HEAD",
        "external": "points outside the detached Git worktree",
    }
    if mode in errors:
        assert errors[mode] in checkout["error"]
        assert git(root, "worktree", "list", "--porcelain").count("worktree ") == 1
        assert not list(storage.iterdir())
        return
    assert "error" not in checkout, checkout
    path = Path(checkout["path"])
    child = Path(checkout["work_dir"])
    assert not path.is_relative_to(root) and child == path / "nested"
    assert (child / "tracked.txt").read_text() == "base"
    assert checkout["base"] == base
    assert "detached" in git(root, "worktree", "list", "--porcelain")
    if mode in {"ignored", "long"}:
        (child / "build").mkdir()
        (child / "build" / "artifact").write_text("retained")
        if mode == "long":
            for i in range(100):
                (child / f"extra-{i:03d}").write_text("x")
    elif mode in {"dirty", "commit"}:
        (child / "output").write_text("child")
        if mode == "commit":
            git(child, "add", "output")
            commit = git(child, "commit-tree", git(child, "write-tree"), "-p", "HEAD", "-m", "child")
            git(child, "update-ref", "HEAD", commit)
    elif mode == "locked":
        git(root, "worktree", "lock", str(path))
    report = invoke(probe, work, action="checkout_finish", checkout=checkout)
    assert file.read_text() == "unsaved parent" and git(root, "rev-parse", "HEAD") == base
    if mode in {"clean", "fallback"}:
        assert report is None and not path.exists()
        assert str(path) not in git(root, "worktree", "list", "--porcelain")
        return
    if mode == "locked":
        assert report["worktree_path"] == str(path) and path.is_dir()
        assert report["git_status"] == "" and "git worktree failed" in report["cleanup_error"]
        return
    assert report["worktree_path"] == str(path) and report["base_commit"] == base and report["cleanup_error"] is None
    assert path.is_dir()
    if mode == "commit":
        assert report["git_status"] == "" and git(child, "rev-parse", "HEAD^") == base
    elif mode == "dirty":
        assert report["git_status"] == "?? nested/output"
    elif mode == "ignored":
        assert report["git_status"] == "!! nested/build/"
    else:
        status = report["git_status"]
        assert status.startswith("!! nested/build/") and status.endswith("…") and len(status) == 600
