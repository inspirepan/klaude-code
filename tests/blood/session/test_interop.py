"""Compare the native session store with Python using isolated, real on-disk sessions."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from itertools import product
from pathlib import Path
from typing import Any

import pytest

from klaude_code.app.process_queries import (
    _brief_turn_activity,
    persisted_status,
    serialize_pending_request,
    session_snapshot,
)
from klaude_code.app.session_index import SessionIndex
from klaude_code.app.session_lease import SessionInUseError, SessionLease
from klaude_code.app.session_state import derive_session_status
from klaude_code.protocol import message, user_interaction
from klaude_code.protocol.models import SessionIdUIExtra, TaskMetadataItem, TodoItem, Usage
from klaude_code.protocol.models.session_status import (
    SessionActiveTurn,
    SessionAttention,
    SessionContinuation,
    SessionError,
    SessionOwnedTasks,
    SessionRuntimeFacts,
)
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
    binary = tmp_path_factory.mktemp("native-session") / "session-probe"
    driver = Path(__file__).with_name("probe.blood")
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", driver, binary, "session"],
        env={**os.environ, "BLOOD": str(Path(compiler).resolve())},
        check=True,
        timeout=120,
    )
    return binary


def invoke(probe: Path, action: str, work: Path, sid: str, stdin: str = "") -> Any:
    result = subprocess.run(
        [probe, action, work, sid],
        input=stdin,
        env={"HOME": str(Path.home())},
        timeout=10,
        capture_output=True,
        check=True,
        text=True,
    )
    return json.loads(result.stdout)


def save(session: Session, entries: list[message.HistoryEvent]) -> None:
    async def flush() -> None:
        try:
            session.append_history(entries)
            await session.wait_for_flush()
        finally:
            await close_default_store()

    asyncio.run(flush())


def compare_snapshots(result: dict[str, Any], session: Session) -> None:
    assert result["snapshot"] == session_snapshot(session)
    assert result["transcript"] == session_snapshot(session, transcript=True)
    assert result["all_turns"] == result["transcript"]
    assert result["last_turn"] == session_snapshot(session, turns=1)
    assert result["persisted"] == persisted_status(session).model_dump(mode="json")
    assert result["live"] == session_snapshot(
        session, status=persisted_status(session), pending=True, summary_only=True
    )
    assert result["brief"] == _brief_turn_activity(
        session.conversation_history, streaming_text="streaming preview"
    ).model_dump(mode="json")
    expected = [
        item.model_dump(mode="json", exclude_none=True, exclude={"created_at"})
        for item in session.get_llm_history()
        if isinstance(item, message.Message)
    ]
    actual = [{k: v for k, v in msg.items() if k != "created_at"} for msg in result["messages"]]
    assert actual == expected


def compare_replay(probe: Path, session: Session, *, finish: bool = True) -> list[dict[str, Any]]:
    native = invoke(probe, "replay" if finish else "active-replay", session.work_dir, session.id)
    reference = list(session.get_history_item(emit_finish=finish))
    assert [row["type"] for row in native] == [type(event).__name__ for event in reference]
    for row, event in zip(native, reference, strict=True):
        expected = event.model_dump(mode="json")
        assert set(row["data"]) == set(expected)
        actual = type(event).model_validate(row["data"]).model_dump(mode="json")
        assert actual.pop("timestamp") == pytest.approx(expected.pop("timestamp"), abs=1e-6)
        assert actual == expected
    return native


def test_status_priority_and_pending_requests(probe: Path, tmp_path: Path) -> None:
    batch: list[dict[str, Any]] = []
    expected: list[dict[str, Any]] = []
    owned = SessionOwnedTasks(active_agents=2, active_shells=1)
    user = SessionAttention(kind="needs_input", code="question", source_session_id="child", request_id="req")
    for running, queued, error, pending, automatic in product((False, True), repeat=5):
        facts = SessionRuntimeFacts(error=SessionError(message="failed") if error else None)
        attention = [user] if pending else []
        for triggers, blocked in product(([], ["queue"], ["agent_result"]), ([], ["paused"], ["execution_failed"])):
            continuation = SessionContinuation.model_validate(
                {"automatic": automatic, "triggers": triggers, "blocked_by": blocked}
            )
            batch.append(
                {
                    "runtime": facts.model_dump(),
                    "running": running,
                    "queued": queued,
                    "attention": [a.model_dump() for a in attention],
                    "continuation": continuation.model_dump(),
                    "owned": owned.model_dump(),
                }
            )
            status = derive_session_status(
                session_id="owner",
                facts=facts,
                running=running,
                queued=queued,
                attention=attention,
                continuation=continuation,
                owned=owned,
            )
            expected.append(status.model_dump(mode="json"))
    question = {
        "id": "q",
        "header": "选择",
        "question": "哪一项？",
        "multi_select": True,
        "options": [{"id": "a", "label": "甲", "description": "说明"}],
    }
    for payload in (
        user_interaction.AskUserQuestionRequestPayload(questions=[]),
        user_interaction.AskUserQuestionRequestPayload.model_validate({"questions": [question, question]}),
        user_interaction.OperationSelectRequestPayload.model_validate(question),
    ):
        request = user_interaction.PendingUserInteractionRequest("req", "child", "tool", None, payload)
        batch.append({"request_id": "req", "session_id": "child", "payload": payload.model_dump(mode="json")})
        expected.append(serialize_pending_request(request))
    assert invoke(probe, "status", tmp_path, "owner", json.dumps(batch, ensure_ascii=False)) == expected


def test_long_history_keeps_all_short_messages_and_index_counts(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    session = Session.create("long-history", work_dir=work)
    entries: list[message.HistoryEvent] = []
    for i in range(10_000):
        parts = message.text_parts_from_str(f"synthetic {i:05d} 本地短消息")
        if i % 2:
            entries.append(message.AssistantMessage(parts=parts))
        else:
            entries.append(message.UserMessage(id=f"row-{i}", parts=parts))
    save(session, entries)
    result = invoke(probe, "read", work, session.id)
    assert result["lines"] == list(range(10_000))
    compare_snapshots(result, Session.load(session.id, work))
    [summary] = invoke(probe, "list", work, session.id)
    assert summary["messages_count"] == 10_000 and len(summary["user_messages"]) == 5_000


def test_python_to_blood_history_snapshots_and_fork(probe: Path, tmp_path: Path, isolated_home: Path) -> None:
    work = (tmp_path / "项目 space").resolve()
    work.mkdir()
    source = Session.create("ABCD012345", work_dir=work)
    source.title = "测试"
    source.name = "worker"
    source.group = "suite"
    source.agent_type = "general"
    source.model_name = "model"
    source.model_config_name = "provider/model"
    source.model_from_role = True
    source.todos = [TodoItem(content="test", status="in_progress")]
    source.file_change_summary.record_created("report.txt")
    source.runtime.active_turn = SessionActiveTurn(id="busy", started=True)
    source.runtime.error = SessionError(message="mock error")
    save(
        source,
        [
            message.UserMessage(parts=message.text_parts_from_str("withdraw")),
            message.InterruptEntry(),
            message.RetractEntry(retracted_text="withdraw", retracted_line=0),
            message.LLMRequestEntry(kind="cache_warm"),
            message.UserMessage(parts=message.text_parts_from_str("first")),
            message.AssistantMessage(parts=message.text_parts_from_str("first answer")),
            message.UserMessage(parts=message.text_parts_from_str("  第二轮   \n\n ×  ")),
            message.CompactionEntry(summary="summary", first_kept_index=1, first_kept_line=6),
            message.AssistantMessage(
                parts=[
                    message.ThinkingTextPart(text="private thoughts"),
                    message.TextPart(text="中𠮷" * 181),
                    message.ToolCallPart(call_id="a", tool_name="Read", arguments_json='{"file_path":"file.txt"}'),
                    message.ToolCallPart(call_id="b", tool_name="Other", arguments_json='{"x":1,"y":[1,2]}'),
                ]
            ),
            message.ToolResultMessage(call_id="a", tool_name="Read", status="success", output_text="data\n" * 90),
            message.AssistantMessage(
                parts=message.text_parts_from_str("final"),
                usage=Usage(
                    input_tokens=12,
                    cached_tokens=100,
                    output_tokens=6,
                    reasoning_tokens=3,
                    input_cost=0.001,
                    context_size=18,
                    context_limit=128000,
                ),
            ),
        ],
    )
    loaded = Session.load(source.id, work)
    result = invoke(probe, "inspect", work, source.id)
    assert Path(result["dir"]) == source.paths(work).session_dir(source.id)
    assert result["lines"] == [1, 2, 4, 5, 6, 7, 8, 9, 10]
    compare_snapshots(result, loaded)
    compare_replay(probe, loaded)
    rows = invoke(probe, "list", work, source.id)
    assert [row["id"] for row in rows] == [source.id]
    index = SessionIndex(home=isolated_home)
    index.reload()
    assert [row.id for row in index.list_all()] == [source.id]
    invoke(probe, "fork", work, source.id)
    forked = Session.load("native-child", work)
    assert forked.model_config_name == source.model_config_name
    assert forked.prompt_cache_key == source.id
    assert not forked.model_from_role
    assert forked.title == "Fork · 测试"
    assert forked.name is None and forked.runtime.active_turn is None
    assert forked.user_messages == loaded.user_messages
    compare_snapshots(invoke(probe, "inspect", work, forked.id), forked)
    compare_replay(probe, forked)


def test_restore_legacy_queues_and_file_state(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    session = Session.create("legacy-queue", work_dir=work)
    session.ensure_meta_exists()
    path = session.paths(work).meta_file(session.id)
    raw = json.loads(path.read_text())
    raw.pop("runtime")
    raw.update(
        updated_at="129.5",
        spawn_kind="headless",
        model_thinking={"reasoning_effort": "high"},
        model_effort_recorded=False,
        headless_queued_turn={"input": {"text": "resume"}, "enqueued_at": 123},
        follow_up_queue=[{"text": "legacy"}, {"text": "bad", "source": "unknown"}],
        pending_follow_ups=[
            {"id": "follow", "input": {"text": "follow-up", "source": "user"}, "enqueued_at": "120.5"},
            {"id": 3, "input": {"text": "bad ID"}},
            {"id": "bad", "input": {"text": "bad time"}, "enqueued_at": None},
        ],
        todos=[{"content": "write", "status": "pending"}, {"content": "stale", "status": "old"}],
        file_tracker={"read": {"mtime": 1.5, "read_complete": True}, "bad": {"size": 12}},
        background_task_ids=["kept", 42],
    )
    path.write_text(json.dumps(raw))
    loaded = Session.load(session.id, work)
    result = invoke(probe, "inspect", work, session.id)
    meta = result["meta"]
    assert meta["runtime"] == loaded.runtime.model_dump(mode="json")
    assert meta["unattended"] == loaded.unattended
    assert meta["model_effort"] == loaded.model_effort
    assert loaded.headless_queued_turn is not None
    queue = meta["headless_queued_turn"]
    assert len(queue.pop("id")) == 32
    assert queue == loaded.headless_queued_turn.model_dump(mode="json", exclude_none=True, exclude={"id"})
    assert len(meta["follow_up_queue"]) == len(loaded.steering_queue) == 1
    legacy = meta["follow_up_queue"][0]
    assert len(legacy.pop("id")) == 32
    assert legacy == loaded.steering_queue[0].model_dump(mode="json", exclude_none=True, exclude={"id"})
    assert meta["pending_follow_ups"] == [v.model_dump(mode="json", exclude_none=True) for v in loaded.follow_up_queue]
    assert meta["todos"] == [item.model_dump(mode="json") for item in loaded.todos]
    assert set(meta["file_tracker"]) == set(loaded.file_tracker)
    assert set(meta["background_task_ids"]) == loaded.background_task_ids
    compare_snapshots(result, loaded)


def test_native_write_python_resume_partial_tail_native_resume(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    sid = "from-blood"
    native = invoke(probe, "create", work, sid)
    loaded = Session.load(sid, work)
    assert loaded.user_messages == ["Hello, 世界"]
    assert loaded.prompt_cache_key == sid
    assert loaded.messages_count == 2
    assert session_snapshot(loaded) == native
    save(loaded, [message.UserMessage(parts=message.text_parts_from_str("next"))])
    path = loaded.paths(work).events_file(sid)
    with path.open("ab") as stream:
        stream.write(b"\xffbad\n\n" + b'{"type":"Unknown","data":{}}\n' + b"{ " + b" " * 10000)
    broken = invoke(probe, "inspect", work, sid)
    assert broken["length"] == 7 and broken["lines"] == [0, 1, 2]
    compare_snapshots(broken, Session.load(sid, work))
    invoke(probe, "append", work, sid)
    current = Session.load(sid, work)
    assert current.messages_count == 4
    assert current.user_messages == ["Hello, 世界", "next"]
    assert session_snapshot(current)["output"] == "resumed"
    repaired = invoke(probe, "inspect", work, sid)
    assert repaired["length"] == 7 and repaired["lines"] == [0, 1, 2, 6]
    compare_snapshots(repaired, current)


def test_session_lease_is_mutually_exclusive_in_both_directions(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    sid = "session-互斥"
    env = {"HOME": str(Path.home())}
    assert invoke(probe, "active", work, sid) is False
    owner = SessionLease(sid)
    try:
        assert invoke(probe, "active", work, sid) is True
        attempt = subprocess.run([probe, "hold", work, sid], env=env, input=b"", timeout=5)
        assert attempt.returncode == 3
    finally:
        owner.close()
    assert invoke(probe, "active", work, sid) is False
    with subprocess.Popen(
        [probe, "hold", work, sid], env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout is not None
        try:
            assert process.stdout.readline().strip() == "ready"
            assert SessionLease.is_active(sid)
            with pytest.raises(SessionInUseError):
                SessionLease(sid)
        finally:
            process.communicate(input="release", timeout=5)
        assert process.returncode == 0
    assert not SessionLease.is_active(sid)


def test_terminal_farewell_only_for_operator_history_in_the_current_project(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    current = Session.create("abcd1234", work_dir=work)
    current.ensure_meta_exists()
    assert invoke(probe, "notice", work, current.id) == ""
    Session.create("abcd2", work_dir=work).ensure_meta_exists()
    Session.create("abcd1235", work_dir=work / "other").ensure_meta_exists()
    Session(id="abcd1236", work_dir=work, parent_session_id=current.id).ensure_meta_exists()
    save(current, [message.UserMessage(parts=message.text_parts_from_str("hello"))])
    short = Session.shortest_unique_prefix(current.id, work)
    assert short == "abcd1"
    assert invoke(probe, "notice", work, current.id) == f"Session ID: {current.id}\nResume with: klaude -r {short}\n"
    save(Session.load(current.id, work), [message.RetractEntry(retracted_line=0, retracted_text="hello")])
    # Re-loading the filtered history also verifies the fallback for pre-index metadata.
    path = current.paths(work).meta_file(current.id)
    data = json.loads(path.read_text())
    data.pop("user_messages_filtered")
    path.write_text(json.dumps(data))
    assert not Session.has_user_messages(current.id, work)
    assert invoke(probe, "notice", work, current.id) == ""


@pytest.mark.parametrize("tool", ["trash", "gio"])
def test_discard_only_owned_empty_terminal_sessions(
    probe: Path, tmp_path: Path, isolated_home: Path, tool: str
) -> None:
    work = tmp_path.resolve()
    session = Session.create(work_dir=work)
    session.ensure_meta_exists()
    paths = session.paths(work)
    path = paths.meta_file(session.id)
    created = path.read_text()
    log = tmp_path / "called"

    def discard() -> bool:
        result = subprocess.run(
            [probe, "trash", work, session.id],
            input=created,
            env={"HOME": str(isolated_home), "PATH": str(tmp_path), "LOG": str(log)},
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return json.loads(result.stdout)

    assert not discard()
    fake = tmp_path / tool
    fake.write_text('#!/bin/sh\nprintf "%s\\n" "$@" > "$LOG"\n')
    fake.chmod(0o700)
    lease = SessionLease(session.id)
    try:
        assert not discard()
    finally:
        lease.close()
    for change in (
        {"created_at": 1},
        {"messages_count": 1},
        {"title": "saved"},
        {"pending_follow_ups": [{"input": {"text": "delayed"}}]},
        {"headless_queued_turn": {"id": "t"}},
        {"parent_session_id": "parent"},
    ):
        path.write_text(json.dumps({**json.loads(created), **change}))
        assert not discard()
    path.write_text(created)
    draft = paths.base_dir / "input" / "drafts" / f"{session.id}.txt"
    draft.parent.mkdir(parents=True)
    draft.write_text(" ")
    assert not discard()
    draft.write_text("")
    events = paths.events_file(session.id)
    events.write_text("invalid line\n")
    assert not discard()
    events.write_text("")
    assert not log.exists()
    assert discard()
    expected = ["trash"] if tool == "gio" else []
    assert log.read_text().splitlines() == [*expected, str(path.parent)]
    (path.parent / "background_tasks").mkdir()
    assert not discard()


def test_native_concurrent_writes_keep_all_rows_and_independent_fields(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    sid = "shared"
    Session.create(sid, work_dir=work).ensure_meta_exists()
    records = [f"record-{index}" for index in range(48)]
    with ThreadPoolExecutor(max_workers=12) as pool:
        assert all(pool.map(lambda name: invoke(probe, name, work, sid), records))
    stored = Session.load(sid, work)
    assert sorted(stored.user_messages) == sorted(records)
    meta = json.loads(stored.paths(work).meta_file(sid).read_text())
    assert all(meta[key] == key for key in records)


def test_replayed_streams_bash_and_retracted_turns(probe: Path, tmp_path: Path) -> None:
    source = Session.create("steps", work_dir=tmp_path.resolve())
    save(
        source,
        [
            message.UserMessage(parts=message.text_parts_from_str("withdraw")),
            message.InterruptEntry(show_notice=False),
            message.RetractEntry(retracted_text="withdraw", retracted_line=0),
            message.UserMessage(parts=message.text_parts_from_str("keep")),
            message.AssistantMessage(
                response_id="r",
                parts=[
                    message.ThinkingTextPart(text="first", duration_s=2.5),
                    message.ThinkingTextPart(text="second", duration_s=1.25),
                    message.TextPart(text="reply"),
                    message.ThinkingTextPart(text="third"),
                    message.TextPart(text="more"),
                ],
            ),
            TaskMetadataItem(),
            message.SideQuestionEntry(question="why", answer="because", cache_hit_rate=0.5),
            message.UserMessage(
                source="bash_mode",
                parts=message.text_parts_from_str(
                    "<bash-input>exit 7</bash-input>\n<bash-stdout>Command exited with code -15\nlog</bash-stdout>"
                ),
            ),
            message.UserMessage(
                source="bash_mode",
                parts=message.text_parts_from_str(
                    "<bash-input>sleep</bash-input><bash-stdout>(command cancelled)</bash-stdout>"
                ),
            ),
            message.UserMessage(parts=message.text_parts_from_str("restart")),
            message.AssistantMessage(parts=message.text_parts_from_str("incomplete"), stop_reason="aborted"),
            message.UserMessage(parts=message.text_parts_from_str("again")),
            message.AssistantMessage(parts=message.text_parts_from_str("last")),
        ],
    )
    session = Session.load(source.id, source.work_dir)
    replay = compare_replay(probe, session)
    compare_replay(probe, session, finish=False)
    user = next(event for event in replay if event["type"] == "UserMessageEvent")
    assert (user["raw_index"], user["line_index"]) == (2, 3)


@pytest.mark.parametrize("partial", [False, True])
def test_replay_interleaves_child_in_its_own_work_dir(probe: Path, tmp_path: Path, partial: bool) -> None:
    work = tmp_path.resolve()
    child_work = work / "other"
    child_work.mkdir()
    child = Session(id="child", work_dir=child_work, created_at=101, parent_session_id="parent")
    at = datetime.fromtimestamp
    save(
        child,
        [
            message.UserMessage(parts=message.text_parts_from_str("child task"), created_at=at(101)),
            message.AssistantMessage(parts=message.text_parts_from_str("child working"), created_at=at(102)),
            message.AssistantMessage(parts=message.text_parts_from_str("child done"), created_at=at(105)),
            TaskMetadataItem(is_partial=partial, created_at=at(106)),
        ],
    )
    parent = Session(id="parent", work_dir=work, created_at=100)
    save(
        parent,
        [
            message.UserMessage(parts=message.text_parts_from_str("start"), created_at=at(100)),
            message.AssistantMessage(
                parts=[message.ToolCallPart(tool_name="Agent", call_id="call-1", arguments_json="{}")],
                response_id="r",
                created_at=at(101),
            ),
            message.SpawnSubAgentEntry(
                session_id=child.id,
                sub_agent_type="finder",
                sub_agent_desc="find",
                work_dir=str(child_work),
                parent_tool_batch_id="r",
                parent_tool_batch_index=0,
                parent_tool_batch_size=1,
                created_at=at(101),
            ),
            message.ToolResultMessage(
                tool_name="Agent",
                call_id="call-1",
                output_text="launched",
                status="success",
                ui_extra=SessionIdUIExtra(session_id=child.id),
                created_at=at(102),
            ),
            message.AssistantMessage(parts=message.text_parts_from_str("parent working"), created_at=at(103)),
            message.AssistantMessage(parts=message.text_parts_from_str("parent done"), created_at=at(110)),
            TaskMetadataItem(created_at=at(111)),
        ],
    )
    compare_replay(probe, Session.load(parent.id, work))


def test_legacy_rewind_sidecars_and_mixed_roles(probe: Path, tmp_path: Path) -> None:
    work = tmp_path.resolve()
    source = Session(id="history", work_dir=work)
    save(
        source,
        [
            message.SystemMessage(parts=[message.TextPart(text="system")]),
            message.UserMessage(parts=[message.TextPart(text="prompt")]),
            message.DeveloperMessage(parts=[message.TextPart(text="<system-reminder>Checkpoint 4</system-reminder>")]),
            message.AssistantMessage(parts=[message.TextPart(text="removed")]),
            message.RewindEntry(
                checkpoint_id=4,
                note="stay here",
                rationale="back",
                reverted_from_index=3,
                original_user_message="prompt",
            ),
            message.ForkSummaryEntry(
                summary="note", source_session_id="parent", source_pivot_index=1, source_message_count=3
            ),
            message.CacheHitRateEntry(cache_hit_rate=0.2, cached_tokens=2, prev_step_input_tokens=10),
            message.FallbackModelConfigWarnEntry(from_model="a", to_model="b", reason="testing"),
            message.StreamErrorItem(error="retry"),
            message.ContextEditEntry(pruned_outputs={"call": "trimmed"}),
            message.AssistantMessage(parts=[message.TextPart(text="done")]),
            message.TaskFileChangeSummaryEntry(),
            message.AwaySummaryEntry(text="recap"),
            message.PromptSuggestionEntry(text="next"),
            message.SideQuestionEntry(question="query", answer="information"),
        ],
    )
    loaded = Session.load(source.id, work)
    compare_snapshots(invoke(probe, "inspect", work, source.id), loaded)
    compare_replay(probe, loaded)
