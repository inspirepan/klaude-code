"""Exercise the full Blood session and tool dispatcher with deterministic model replies."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from tests.blood.tasks.native import OWNER, build_probe, git, invoke

from klaude_code.protocol import message
from klaude_code.protocol.background_task import BackgroundTaskSnapshot
from klaude_code.protocol.models import TaskMetadataItem
from klaude_code.session import Session

FORK = "general-purpose-fork-context"
GENERAL = "general-purpose"


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return build_probe(tmp_path_factory, "live")


def call(tool: str, call_id: str, **args: Any) -> message.ToolCallPart:
    return message.ToolCallPart(call_id=call_id, tool_name=tool, arguments_json=json.dumps(args))


def agent(call_id: str = "launch", **options: Any) -> message.ToolCallPart:
    return call("Agent", call_id, description="inspect", prompt="child task", **options)


def reply(*parts: message.ToolCallPart | str, response_id: str | None = None) -> dict[str, Any]:
    row = message.AssistantMessage(
        response_id=response_id,
        parts=[message.TextPart(text=p) if isinstance(p, str) else p for p in parts],
    )
    return row.model_dump(mode="json", exclude_none=True)


def launch(live: Path, work: Path, *tools: message.ToolCallPart, **options: Any) -> dict[str, Any]:
    response_id = options.pop("response_id", None)
    children = options.pop("child_replies", [reply("child answer")])
    row = invoke(
        live,
        work,
        prompt="parent input",
        owner_replies=[reply(*tools, response_id=response_id), reply("sent")],
        child_replies=children,
        **options,
    )
    assert not row.get("error") and not row["fault"]
    assert all(not c["fault"] for c in row["children"])
    return row


def inputs(session: Session) -> list[message.UserMessage]:
    return [row for row in session.conversation_history if isinstance(row, message.UserMessage)]


def persisted(work: Path, tid: str) -> BackgroundTaskSnapshot:
    path = Session.paths(work).session_dir(OWNER) / "background_tasks" / f"{tid}.json"
    return BackgroundTaskSnapshot.model_validate_json(path.read_text())


@pytest.mark.parametrize("mode", ["clean", "dirty", "stop", "background", "teardown"])
def test_agent_checkout_delegation_through_release(live: Path, tmp_path: Path, mode: str) -> None:
    work = (tmp_path / "repo").resolve()
    work.mkdir()
    git(work, "init", "--quiet")
    file = work / "tracked"
    file.write_text("base")
    git(work, "add", ".")
    base = git(work, "commit-tree", git(work, "write-tree"), "-m", "base")
    git(work, "update-ref", "HEAD", base)
    file.write_text("unsaved")
    replies = [] if mode == "teardown" else [reply("done")]
    if mode == "dirty":
        replies.insert(0, reply(call("Write", "write", file_path="child.txt", content="child\n")))
    if mode == "background":
        replies.insert(0, reply(call("Bash", "bg", command="sleep 10", run_in_background=True)))
    state = launch(live, work, agent(isolation="worktree"), child_replies=replies, stop=mode == "stop")
    [child] = state["children"]
    [record] = state["tasks"]
    tid = record["ref"]["task_id"]
    task = persisted(work, tid)
    directory = Path(child["dir"])
    assert not directory.is_relative_to(work)
    assert git(work, "rev-parse", "HEAD") == base and file.read_text() == "unsaved"
    assert task.ref.session_id and task.result
    loaded = Session.load(task.ref.session_id, directory)
    assert loaded.parent_session_id == OWNER
    assert loaded.agent_type == GENERAL
    if mode == "background":
        directory_path = Session.paths(directory).session_dir(task.ref.session_id)
        [log] = (directory_path / "background_tasks").glob("*.json")
        shell = BackgroundTaskSnapshot.model_validate_json(log.read_text())
        assert shell.ref.kind == "shell" and shell.shell and shell.shell.background
        assert shell.status == "stopped" and shell.expected_stop
    if mode in {"stop", "teardown"}:
        assert task.status == "stopped" and task.expected_stop
        assert task.result.error and task.result.text == "task cancelled"
    else:
        assert task.status == "completed" and task.result.text == "done"
    if mode == "dirty":
        tree = task.result.worktree
        assert tree and Path(tree.worktree_path) == directory and tree.base_commit == base
        assert (directory / "child.txt").read_text() == "child\n" and not (work / "child.txt").exists()
        assert (directory / "tracked").read_text() == "base"
        assert record["activity"]["last_tool"]["call_id"] == "write"
        assert record["activity"]["last_tool"]["summary"].startswith("file_path=child.txt")
        assert record["activity"]["last_tool"]["output_preview"]
    else:
        assert task.result.worktree is None and not directory.exists()
        assert git(work, "worktree", "list", "--porcelain").count("worktree ") == 1
    if mode not in {"clean", "dirty"}:
        return
    follow = invoke(
        live,
        work,
        request={"action": "send", "task_id": tid, "message": "follow-up"},
        child_replies=[reply("second answer")],
    )
    if mode == "clean":
        assert "Sub-agent workspace no longer exists" in follow["response"]["error"]
        assert len(follow["tasks"]) == 1
        return
    [again] = follow["children"]
    assert again["dir"] == str(directory)
    assert len(follow["tasks"]) == 2
    [new] = follow["response"]["tasks"]
    assert new["ref"]["task_id"] != tid and new["ref"]["session_id"] == task.ref.session_id
    result = persisted(work, new["ref"]["task_id"]).result
    assert result and result.text == "second answer" and not result.file_changes


@pytest.mark.parametrize("response_id", [None, "provider-response"])
def test_mixed_step_batches_and_fork_boundaries(live: Path, tmp_path: Path, response_id: str | None) -> None:
    work = tmp_path.resolve()
    first = call("Write", "parent-write", file_path="before.txt", content="before\n")
    second = call("Read", "read", file_path="before.txt")
    row = launch(live, work, first, agent("a", type=FORK), second, agent("b"), response_id=response_id)
    assert row["remaining"] == 0 and len(row["tasks"]) == 2
    owner = Session.load(OWNER, work)
    spawns = [item for item in owner.conversation_history if isinstance(item, message.SpawnSubAgentEntry)]
    assert len(spawns) == 2
    for i, spawn in enumerate(spawns):
        task = persisted(work, row["tasks"][i]["ref"]["task_id"])
        assert task.ref.session_id == spawn.session_id
        for item in (task, spawn):
            assert item.parent_tool_batch_id == (response_id or "tool-step:a")
            assert item.parent_tool_batch_index == i and item.parent_tool_batch_size == 2
        child = Session.load(spawn.session_id, work)
        assert child.parent_session_id == OWNER
        texts = [message.join_text_parts(m.parts) for m in inputs(child)]
        if i == 0:
            assert texts[0] == "parent input" and texts[-1] == "child task" and len(texts) == 3
            assert "newly spawned agent" in texts[1] and child.prompt_cache_key == "lineage"
            assert not any(
                isinstance(e, (message.ToolResultMessage, message.SpawnSubAgentEntry))
                for e in child.conversation_history
            )
        else:
            assert texts == ["child task"] and child.prompt_cache_key != "lineage"


def test_fork_before_first_assistant_keeps_user_input(live: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    out = invoke(
        live,
        work,
        prompt="keep me",
        args={"type": FORK, "prompt": "child task", "description": "inspect"},
        child_replies=[reply("done")],
    )
    [task] = out["tasks"]
    child = Session.load(task["ref"]["session_id"], work)
    assert [message.join_text_parts(m.parts) for m in inputs(child)][::2] == ["keep me", "child task"]


@pytest.mark.parametrize("stop", [False, True])
def test_child_reports_before_shell_exit_and_stops_only_its_own_run(live: Path, tmp_path: Path, stop: bool) -> None:
    work = tmp_path.resolve()
    first_shell = reply(call("Bash", "first-shell", command="sleep 10", run_in_background=True))
    second_shell = reply(call("Bash", "second-shell", command="sleep 11", run_in_background=True))
    row = launch(
        live,
        work,
        agent(),
        child_replies=[first_shell, reply("done")],
        follow_up=[second_shell] if stop else [second_shell, reply("done again")],
        stop_follow_up=stop,
    )
    assert row["remaining"] == 0 and not row["follow"].get("error")
    first, second = [persisted(work, task["ref"]["task_id"]) for task in row["tasks"]]
    assert first.status == "completed" and first.result and first.result.text == "done"
    assert first.ref.session_id == second.ref.session_id and row["follow"]["kept"]
    assert second.status == ("stopped" if stop else "completed")
    assert second.result and second.result.text == ("task cancelled" if stop else "done again")
    earlier, latest = row["follow"]["shells"]
    assert earlier["status"] == "running" and latest["status"] == ("stopped" if stop else "running")
    assert first.ref.session_id
    directory = Session.paths(work).session_dir(first.ref.session_id)
    for shell in (earlier, latest):
        path = directory / "shell_tasks" / f"{shell['task_id']}.json"
        snapshot = json.loads(path.read_text())
        assert snapshot["status"] == "stopped" and "_agent_task" not in snapshot


@pytest.mark.parametrize("mode", ["all", "children", "acp", "shell"])
def test_stop_scope_after_child_accepts_new_input(live: Path, tmp_path: Path, mode: str) -> None:
    replies = [reply(call("Bash", "bg", command="sleep 10", run_in_background=True)), reply("done")]
    row = launch(live, tmp_path.resolve(), agent(), child_replies=replies, stop_branch=mode)
    assert row["remaining"] == 0 and row["tasks"][0]["status"] == "completed"
    assert row["branch"] == {
        "owner": mode in {"children", "shell"},
        "child": mode == "shell",
        "shell": "running" if mode == "children" else "stopped",
    }


@pytest.mark.parametrize("stop", [False, True])
def test_follow_up_keeps_idle_child_permissions_and_lease(live: Path, tmp_path: Path, stop: bool) -> None:
    work = tmp_path.resolve()
    child_work = work / "child"
    child_work.mkdir()
    row = launch(live, work, agent(workdir="child"), stop_children=stop, follow_up=[reply("follow-up answer")])
    follow = row["follow"]
    assert not follow.get("error") and follow["kept"]
    assert "already running" in follow["busy"]["error"]
    assert row["remaining"] == 0
    first, second = [persisted(work, task["ref"]["task_id"]) for task in row["tasks"]]
    assert first.status == ("stopped" if stop else "completed")
    assert second.ref.session_id and first.ref.session_id == second.ref.session_id
    assert first.ref.operation_id != second.ref.operation_id and first.ref.task_id != second.ref.task_id
    assert second.status == "completed" and second.result and second.result.text == "follow-up answer"
    assert second.description == "Follow-up: inspect"
    assert second.result.metadata and second.result.metadata.description == "inspect"
    if stop:
        assert first.result and first.result.text == "task cancelled"
    assert second.parent_tool_batch_id is None and second.parent_tool_batch_size is None
    assert follow["response"]["tasks"][0]["ref"]["task_id"] == second.ref.task_id
    child = Session.load(second.ref.session_id, child_work)
    assert message.join_text_parts(inputs(child)[-1].parts) == "follow up"
    owner = Session.load(OWNER, work)
    assert len([i for i in owner.conversation_history if isinstance(i, message.SpawnSubAgentEntry)]) == 1
    assert owner.background_task_ids == {first.ref.task_id, second.ref.task_id}


@pytest.mark.parametrize(
    "args,error",
    [
        ({"workdir": "missing"}, "workdir does not exist"),
        ({"workdir": "file.txt"}, "workdir is not a directory"),
        ({"workdir": "", "type": FORK, "isolation": "worktree"}, "requires an independent-context Agent"),
        ({"workdir": ".", "type": FORK}, "workdir is not supported"),
        ({"workdir": 123, "isolation": "worktree"}, "Omit workdir"),
        ({"isolation": " worktree "}, "isolation must be"),
    ],
)
def test_invalid_child_workspace_does_not_create_a_task(
    live: Path, tmp_path: Path, args: dict[str, Any], error: str
) -> None:
    work = tmp_path.resolve()
    (work / "file.txt").write_text("unchanged")
    out = invoke(live, work, args={**args, "description": "inspect", "prompt": "never sent"})
    assert out["tasks"] == [] and out["children"] == []
    assert out["launch"]["status"] == "error" and error in out["launch"]["output_text"]


def test_parent_resume_and_repeated_reads_do_not_double_deliver_or_account(live: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    first = call("Write", "before", file_path="before.txt", content="before\n")
    child = call("Write", "child-write", file_path="child.txt", content="after\nfinal\n")
    row = launch(
        live, work, first, agent(type=FORK), steer="steering", child_replies=[reply(child), reply("child answer")]
    )
    [record] = row["tasks"]
    tid = record["ref"]["task_id"]
    loaded = Session.load(record["ref"]["session_id"], work)
    sent = inputs(loaded)[-1]
    assert sent.source in {"user", None} and message.join_text_parts(sent.parts) == "steering"
    assert sent.peer_message is None
    assert row["management"]["output"] == f"Steered running agent task {tid}."
    snapshot = persisted(work, tid)
    assert snapshot.parent_tool_batch_id == "tool-step:launch" and snapshot.parent_tool_batch_size == 1
    assert not snapshot.delivered
    assert snapshot.result and snapshot.result.file_changes
    assert sum(c.added for c in snapshot.result.file_changes) == 2
    request = {"action": "output", "task_id": tid}
    other = invoke(live, work, owner="other", request=request)
    assert other["tasks"] == [] and other["response"]["error"] == "Task not found in this owner session"
    assert not persisted(work, tid).delivered
    restored = invoke(live, work, request=request)
    assert restored["paused"] == "process_restart" and restored["wake"] == snapshot.delivery_id
    assert restored["response"]["output"] == "child answer" and not persisted(work, tid).delivered
    invoke(live, work, resume=True, owner_replies=[reply("processed")])
    assert persisted(work, tid).result_read
    again = invoke(live, work, request=request)
    assert again["wake"] == "" and not again["paused"]
    parent = Session.load(OWNER, work)
    reports = [item for item in inputs(parent) if item.source == "task_completion"]
    assert len(reports) == 1 and reports[0].id == snapshot.delivery_id
    metadata = [
        item
        for item in parent.conversation_history
        if isinstance(item, TaskMetadataItem) and item.background_task_id == tid
    ]
    assert len(metadata) == 1
    assert parent.file_change_summary.diff_lines_added == 3 and parent.background_task_ids == {tid}


@pytest.mark.parametrize(
    "preference,override,expected",
    [
        ("child", None, "child"),
        (["missing", "child", "backup"], None, "child"),
        ("child@fixture", None, "child@fixture"),
        ("child", "backup", "backup"),
    ],
)
def test_raw_model_preferences_survive_provider_resolution(
    live: Path, tmp_path: Path, preference: str | list[str], override: str | None, expected: str
) -> None:
    work = tmp_path.resolve()
    config = {
        "main_model": "main",
        "sub_agent_models": {GENERAL: preference},
        "provider_list": [
            {
                "provider_name": "fixture",
                "protocol": "openai",
                "api_key": "fake",
                "model_list": [{"model_name": name, "model_id": name} for name in ("main", "child", "backup")],
            }
        ],
    }
    row = launch(live, work, agent(model=override), config=config, default_model="main")
    [child] = row["children"]
    loaded = Session.load(child["id"], work)
    assert loaded.model_config_name == expected
    assert loaded.model_from_role == (override is None)
    if isinstance(preference, list):
        assert child["models"][:2] == ["child@fixture", "backup@fixture"]
    else:
        assert child["models"][0] == f"{expected.split('@')[0]}@fixture"
