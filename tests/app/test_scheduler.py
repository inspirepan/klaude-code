from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from klaude_code.agent.attachments.autonomy import autonomy_attachment
from klaude_code.agent.attachments.state import reset_attachment_loaded_flags
from klaude_code.app.process_queries import format_tool_call_activity
from klaude_code.app.scheduler import (
    HeadlessRuntime,
    SessionActivityTracker,
)
from klaude_code.app.session_index import SessionSummary, SessionTargetError
from klaude_code.app.session_index import resolve_session_target as _resolve_target
from klaude_code.protocol import events, message, op
from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference
from klaude_code.protocol.message import QueuedUserInput, UserInputPayload
from klaude_code.protocol.models.session_status import SessionError
from klaude_code.session.session import Session
from klaude_code.session.store import get_store_for_path


def _empty_task_manager() -> SimpleNamespace:
    return SimpleNamespace(session_tasks_snapshot=lambda _owner: [], has_restored_results=lambda _owner: False)


@pytest.mark.parametrize("mode", ["coalesce", "user-preempts", "busy-peer-retry"])
def test_idle_background_completion_wake(tmp_path: Path, mode: str) -> None:
    async def test() -> None:
        session = Session.create(work_dir=tmp_path)
        pending: list[BackgroundTaskSnapshot] = []
        submitted: list[op.Operation] = []
        admitted_results: list[str] = []
        started = asyncio.Event()
        agent = SimpleNamespace(session=session, peek_next_steering=lambda: None, signal_task_result=lambda: None)
        actor = SimpleNamespace(
            get_agent=lambda: agent,
            snapshot=lambda: SimpleNamespace(is_idle=True, active_root_task=None, child_task_count=0),
            pending_requests_snapshot=lambda: [],
        )

        async def submit(operation: op.Operation) -> str:
            submitted.append(operation)
            admitted_results.extend(task.ref.task_id for task in pending)
            started.set()
            return operation.id

        facade = SimpleNamespace(
            session_registry=SimpleNamespace(get_session_actor=lambda _: actor, list_session_actors=lambda: []),
            task_manager=SimpleNamespace(
                pending_results=AsyncMock(side_effect=lambda *_: list(pending)),
                session_tasks_snapshot=lambda _: pending,
                has_restored_results=lambda _: False,
            ),
            emit_event=AsyncMock(),
            submit=submit,
        )
        scheduler = HeadlessRuntime(cast(Any, facade), task_result_coalesce_seconds=0.03)

        def complete(task_id: str) -> None:
            pending.append(
                BackgroundTaskSnapshot(
                    ref=TaskReference(kind="agent", owner_session_id=session.id, task_id=task_id, run_id=task_id),
                    status="completed",
                    started_at=0,
                    delivery_id=f"task-result:{task_id}",
                )
            )
            scheduler._on_background_tasks_updated(
                events.BackgroundTasksUpdatedEvent(session_id=session.id, tasks=pending)
            )

        try:
            if mode == "busy-peer-retry":
                lock = scheduler._scheduling_locks.setdefault(session.id, asyncio.Lock())
                async with lock:
                    complete("first")
                    # Let the deadline fire and the wake either wait for the lock or finish.
                    timer = scheduler._task_result_timers[session.id]
                    timer.cancel()
                    scheduler._task_result_deadline(session.id)
                    await asyncio.sleep(0)
                    assert submitted == []
                await asyncio.wait_for(started.wait(), 1)
                assert isinstance(submitted[0], op.ContinueAgentOperation)
                assert admitted_results == ["first"]
                return
            complete("first")
            timer = scheduler._task_result_timers[session.id]
            await asyncio.sleep(0)
            complete("second")
            assert scheduler._task_result_timers[session.id] is timer
            assert scheduler.has_scheduled_work() and submitted == []
            if mode == "user-preempts":
                await scheduler._consume_one(  # pyright: ignore[reportPrivateUsage]
                    events.OperationAcceptedEvent(
                        session_id=session.id,
                        operation_id="user-op",
                        operation_type=op.OperationType.RUN_AGENT.value,
                    )
                )
                assert timer.cancelled()
                assert submitted == []
            else:
                await asyncio.wait_for(started.wait(), 1)
                assert isinstance(submitted[0], op.ContinueAgentOperation)
                assert len(submitted) == 1 and admitted_results == ["first", "second"]
        finally:
            await scheduler.aclose()

    asyncio.run(test())


def _summary(session_id: str, *, name: str | None = None, archived: bool = False) -> SessionSummary:
    return SessionSummary(
        id=session_id,
        created_at=1.0,
        updated_at=2.0,
        work_dir="/tmp/x",
        title=None,
        user_messages=[],
        messages_count=0,
        model_name=None,
        archived=archived,
        todos=[],
        file_change_summary={},
        name=name,
    )


@pytest.mark.parametrize("loaded", [False, True], ids=["cold", "live"])
def test_interrupt_rejects_failed_durable_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, loaded: bool
) -> None:
    session = Session.create(work_dir=tmp_path)
    session.runtime.control.paused = True
    session.persist_runtime()
    queued = QueuedUserInput(input=UserInputPayload(text="keep pending when cancellation fails"))
    assert Session.persist_headless_queued_turn(session.id, tmp_path, queued_turn=queued)
    session.headless_queued_turn = queued
    actor = SimpleNamespace(get_agent=lambda: SimpleNamespace(session=session)) if loaded else None
    runtime = HeadlessRuntime(
        cast(Any, SimpleNamespace(session_registry=SimpleNamespace(get_session_actor=lambda _: actor)))
    )
    monkeypatch.setattr(Session, "persist_headless_queued_turn", lambda *_args, **_kwargs: False)

    with pytest.raises(RuntimeError, match="Failed to cancel persisted input"):
        asyncio.run(runtime.prepare_interrupt(session.id, tmp_path))

    persisted = Session.load_meta(session.id, tmp_path)
    assert persisted.headless_queued_turn is not None
    assert persisted.headless_queued_turn.id == queued.id
    assert persisted.runtime.control.paused
    assert session.headless_queued_turn.id == queued.id


def test_status_event_recomputes_only_session_and_ancestors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    actors: dict[str, Any] = {}
    requests: list[Any] = []
    emitted: list[events.SessionStatusEvent] = []
    snapshots: list[str] = []
    for session_id, parent_id in (("root", None), ("parent", "root"), ("child", "parent"), ("unrelated", None)):
        session = Session(id=session_id, work_dir=tmp_path, parent_session_id=parent_id)
        agent = SimpleNamespace(session=session, peek_next_steering=lambda: None)
        actors[session_id] = SimpleNamespace(
            session_id=session_id,
            get_agent=lambda agent=agent: agent,
            snapshot=lambda: SimpleNamespace(active_root_task=None, child_task_count=0),
            pending_requests_snapshot=(lambda: requests) if session_id == "child" else (lambda: []),
        )

    def task_snapshot(owner: str) -> list[Any]:
        snapshots.append(owner)
        return []

    async def emit(event: events.SessionStatusEvent) -> None:
        emitted.append(event)

    runtime = HeadlessRuntime(
        cast(
            Any,
            SimpleNamespace(
                session_registry=SimpleNamespace(
                    get_session_actor=actors.get, list_session_actors=lambda: list(actors.values())
                ),
                task_manager=SimpleNamespace(
                    session_tasks_snapshot=task_snapshot, has_restored_results=lambda _: False
                ),
                emit_event=emit,
            ),
        )
    )
    recomputed: list[str] = []
    original = runtime.session_status

    def status(session_id: str):
        recomputed.append(session_id)
        return original(session_id)

    monkeypatch.setattr(runtime, "session_status", status)

    async def check() -> None:
        await runtime.publish_statuses("unrelated")
        recomputed.clear()
        snapshots.clear()
        emitted.clear()
        requests.append(SimpleNamespace(session_id="child", request_id="question", source="tool"))
        await runtime._consume_one(
            events.UserInteractionResolvedEvent(session_id="child", request_id="old-question", status="submitted")
        )
        assert recomputed == ["child", "parent", "root"]
        assert snapshots == recomputed
        assert [event.session_id for event in emitted] == recomputed
        assert all(event.status.category == "needs_you" for event in emitted)
        assert all(event.status.attention[0].source_session_id == "child" for event in emitted)

        requests.clear()
        emitted.clear()
        await runtime._consume_one(
            events.UserInteractionResolvedEvent(session_id="child", request_id="question", status="submitted")
        )
        assert [event.session_id for event in emitted] == ["child", "parent", "root"]
        assert all(event.status.category == "idle" for event in emitted)

    asyncio.run(check())


class TestResolveTarget:
    def test_exact_id(self) -> None:
        summaries = [_summary("abcd1234"), _summary("abzz9999")]
        assert _resolve_target(summaries, "abcd1234").id == "abcd1234"

    def test_unique_prefix(self) -> None:
        summaries = [_summary("abcd1234"), _summary("efgh5678")]
        assert _resolve_target(summaries, "ab").id == "abcd1234"

    def test_name_match_beats_prefix(self) -> None:
        summaries = [_summary("abcd1234"), _summary("efgh5678", name="abcd")]
        assert _resolve_target(summaries, "abcd").id == "efgh5678"

    def test_ambiguous_prefix_lists_candidates(self) -> None:
        summaries = [_summary("abcd1234"), _summary("abzz9999")]
        with pytest.raises(SessionTargetError) as exc_info:
            _resolve_target(summaries, "ab")
        assert exc_info.value.kind == "ambiguous"
        assert set(exc_info.value.candidates) == {"abcd1234", "abzz9999"}

    def test_duplicate_name_remains_ambiguous_even_if_archived(self) -> None:
        summaries = [_summary("abcd1234", name="dup", archived=True), _summary("efgh5678", name="dup")]
        with pytest.raises(SessionTargetError, match="ambiguous"):
            _resolve_target(summaries, "dup")

    def test_unknown_target_not_found(self) -> None:
        with pytest.raises(SessionTargetError) as exc_info:
            _resolve_target([_summary("abcd1234")], "zzzz")
        assert exc_info.value.kind == "not_found"


class TestFormatToolCallActivity:
    def test_extracts_primary_argument(self) -> None:
        assert format_tool_call_activity("Bash", '{"command": "uv run pytest"}') == "Bash: uv run pytest"

    def test_truncates_long_arguments(self) -> None:
        label = format_tool_call_activity("Bash", '{"command": "' + "x" * 200 + '"}', max_len=40)
        assert len(label) == 40
        assert label.endswith("…")

    def test_non_json_arguments(self) -> None:
        assert format_tool_call_activity("Edit", "not json") == "Edit: not json"

    def test_no_arguments(self) -> None:
        assert format_tool_call_activity("TodoWrite", "") == "TodoWrite"


class TestAutonomyAttachment:
    def test_injects_once_for_headless(self, tmp_path: Path) -> None:
        session = Session.create(work_dir=tmp_path)
        session.unattended = True
        first = asyncio.run(autonomy_attachment(session))
        assert first is not None
        part = first.parts[0]
        assert isinstance(part, message.TextPart)
        assert "running unattended" in part.text
        assert asyncio.run(autonomy_attachment(session)) is None

    def test_skips_interactive_sessions(self, tmp_path: Path) -> None:
        session = Session.create(work_dir=tmp_path)
        assert asyncio.run(autonomy_attachment(session)) is None

    def test_reinjects_after_compaction_reset(self, tmp_path: Path) -> None:
        session = Session.create(work_dir=tmp_path)
        session.unattended = True
        assert asyncio.run(autonomy_attachment(session)) is not None
        reset_attachment_loaded_flags(session.file_tracker)
        assert asyncio.run(autonomy_attachment(session)) is not None


def test_restore_session_preserves_durable_queues_and_failed_state(isolated_home: Path, tmp_path: Path) -> None:
    del isolated_home
    runtime = cast(Any, SimpleNamespace(task_manager=_empty_task_manager(), session_registry=SimpleNamespace()))

    failed = Session.create(work_dir=tmp_path)
    failed.spawn_kind = "headless"
    failed.ensure_meta_exists()
    failed.runtime.error = SessionError(message="Execution failed.")
    failed.persist_runtime()
    failed.set_follow_up_queue([QueuedUserInput(input=UserInputPayload(text="failed pending"))])

    paused = Session.create(work_dir=tmp_path)
    paused.spawn_kind = "headless"
    paused.runtime.control.paused = True
    paused.persist_runtime()
    paused.set_follow_up_queue([QueuedUserInput(input=UserInputPayload(text="paused pending"))])

    rebuilt = HeadlessRuntime(runtime)
    rebuilt.restore_session(failed.id, tmp_path)
    rebuilt.restore_session(paused.id, tmp_path)

    assert rebuilt.tracker.is_failed(failed.id)
    assert Session.load_meta(paused.id, tmp_path).runtime.control.paused


def test_cancel_before_history_confirmation_keeps_durable_turn(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home

    async def _test() -> None:
        session = Session.create(work_dir=tmp_path)
        session.spawn_kind = "headless"
        session.ensure_meta_exists()
        turn_id = "durable-turn"
        Session.persist_headless_queued_turn(
            session.id,
            tmp_path,
            queued_turn=QueuedUserInput(id=turn_id, input=UserInputPayload(text="keep me"), enqueued_at=1.0),
        )
        flush_confirmation = asyncio.Event()

        async def _wait_for_flush(_session: Session) -> None:
            await flush_confirmation.wait()

        monkeypatch.setattr(Session, "wait_for_flush", _wait_for_flush)
        actor = SimpleNamespace(get_agent=lambda: SimpleNamespace(session=session))

        async def _submit(operation: Any) -> str:
            session.append_history(
                [message.UserMessage(id=operation.id, parts=message.text_parts_from_str(operation.input.text))]
            )
            return cast(str, operation.id)

        runtime_facade = cast(
            Any,
            SimpleNamespace(
                task_manager=_empty_task_manager(),
                session_registry=SimpleNamespace(
                    list_session_actors=lambda: [], get_session_actor=lambda _session_id: actor
                ),
                emit_event=lambda _event: asyncio.sleep(0),
                submit=_submit,
                wait_for=lambda _operation_id: asyncio.sleep(0),
            ),
        )
        runtime = HeadlessRuntime(runtime_facade)
        task = asyncio.create_task(
            runtime._start_turn(  # pyright: ignore[reportPrivateUsage]
                session.id,
                UserInputPayload(text="keep me"),
                turn_id=turn_id,
                clear_queued_work_dir=tmp_path,
            )
        )
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert Session.load_meta(session.id, tmp_path).headless_queued_turn is not None
        flush_confirmation.set()
        await asyncio.sleep(0)

    asyncio.run(_test())


def test_queued_turn_clear_does_not_remove_a_later_turn(isolated_home: Path, tmp_path: Path) -> None:
    del isolated_home
    session = Session.create(work_dir=tmp_path)
    session.spawn_kind = "headless"
    session.ensure_meta_exists()
    Session.persist_headless_queued_turn(
        session.id,
        tmp_path,
        queued_turn=QueuedUserInput(id="first", input=UserInputPayload(text="first"), enqueued_at=1.0),
    )
    Session.persist_headless_queued_turn(
        session.id,
        tmp_path,
        queued_turn=QueuedUserInput(id="second", input=UserInputPayload(text="second"), enqueued_at=2.0),
    )

    assert not Session.persist_headless_queued_turn(
        session.id,
        tmp_path,
        expected_turn_id="first",
    )
    restored = Session.load_meta(session.id, tmp_path)
    assert restored.headless_queued_turn is not None
    assert restored.headless_queued_turn.id == "second"
    assert restored.headless_queued_turn.input == UserInputPayload(text="second")


def test_legacy_queued_turn_is_read_once_and_new_write_removes_old_keys(isolated_home: Path, tmp_path: Path) -> None:
    del isolated_home
    session = Session.create(work_dir=tmp_path)
    session.ensure_meta_exists()
    store = get_store_for_path(tmp_path)
    assert store.update_meta(
        session.id,
        {
            "headless_queued_prompt": {"text": "legacy"},
            "headless_queued_turn_id": "legacy-turn",
            "headless_queued_at": 12.5,
        },
    )

    loaded = Session.load_meta(session.id, tmp_path)
    assert loaded.headless_queued_turn == QueuedUserInput(
        id="legacy-turn", input=UserInputPayload(text="legacy"), enqueued_at=12.5
    )
    assert Session.persist_headless_queued_turn(session.id, tmp_path, expected_turn_id="legacy-turn")
    cleared = store.load_meta(session.id)
    assert cleared is not None
    assert (
        not {
            "headless_queued_turn",
            "headless_queued_prompt",
            "headless_queued_turn_id",
            "headless_queued_at",
        }
        & cleared.keys()
    )

    replacement = QueuedUserInput(id="new-turn", input=UserInputPayload(text="new"), enqueued_at=13.0)
    assert Session.persist_headless_queued_turn(session.id, tmp_path, queued_turn=replacement)

    raw = store.load_meta(session.id)
    assert raw is not None
    assert raw["headless_queued_turn"] == replacement.model_dump(mode="json", exclude_none=True)
    assert not {"headless_queued_prompt", "headless_queued_turn_id", "headless_queued_at"} & raw.keys()


def test_restore_acknowledges_completed_turn_before_queue_ack(isolated_home: Path, tmp_path: Path) -> None:
    del isolated_home
    session = Session.create(work_dir=tmp_path)
    session.spawn_kind = "headless"
    session.ensure_meta_exists()
    Session.persist_headless_queued_turn(
        session.id,
        tmp_path,
        queued_turn=QueuedUserInput(
            id="completed-turn", input=UserInputPayload(text="already completed"), enqueued_at=1.0
        ),
    )
    reloaded = Session.load_meta(session.id, tmp_path)
    reloaded.runtime.completed_input_id = "completed-turn"
    reloaded.persist_runtime()

    runtime = HeadlessRuntime(
        cast(Any, SimpleNamespace(task_manager=_empty_task_manager(), session_registry=SimpleNamespace()))
    )
    runtime.restore_session(session.id, tmp_path)

    assert Session.load_meta(session.id, tmp_path).headless_queued_turn is None


@pytest.mark.parametrize("started", [True, False], ids=["started", "unknown"])
def test_restore_started_or_unknown_turn_preserves_input_but_requires_explicit_resume(
    tmp_path: Path, started: bool
) -> None:
    session = Session.create(work_dir=tmp_path)
    session.spawn_kind = "headless"
    session.ensure_meta_exists()
    queued = QueuedUserInput(id="started-input", input=UserInputPayload(text="side effects may have happened"))
    Session.persist_headless_queued_turn(session.id, tmp_path, queued_turn=queued)
    if started:
        session.begin_turn(queued.id)
    else:
        session.persist_runtime()
    runtime = HeadlessRuntime(cast(Any, SimpleNamespace()))
    runtime.restore_session(session.id, tmp_path)

    loaded = Session.load_meta(session.id, tmp_path)
    assert loaded.headless_queued_turn == queued
    assert loaded.runtime.active_turn is None
    if started:
        assert loaded.runtime.last_turn is not None and loaded.runtime.last_turn.result == "interrupted"
        assert loaded.runtime.control.reason == "process_restart"
    else:
        assert loaded.runtime.last_turn is None
        assert loaded.runtime.control.reason == "execution_state_unknown"


def test_cancelled_steering_stays_queued_until_turn_confirmation(
    isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home

    async def _test() -> None:
        queued = QueuedUserInput(id="follow-up", input=UserInputPayload(text="do not lose"), enqueued_at=1.0)
        session = Session.create(work_dir=tmp_path)
        session.spawn_kind = "headless"
        session.steering_queue = [queued]
        session.ensure_meta_exists()

        class FakeAgent:
            def __init__(self) -> None:
                self.session = session
                self.queue = list(session.steering_queue)
                self.in_flight: QueuedUserInput | None = None

            def peek_next_steering_record(self) -> QueuedUserInput | None:
                return self.queue[0] if self.queue else None

            def peek_next_steering(self) -> UserInputPayload | None:
                return self.queue[0].input if self.queue else None

            def steering_records(self) -> tuple[QueuedUserInput, ...]:
                return tuple(self.queue)

            def begin_steering(self, item_id: str) -> bool:
                if not self.queue or self.queue[0].id != item_id:
                    return False
                self.in_flight = self.queue.pop(0)
                return True

            def acknowledge_steering(self, item_id: str, *, next_enqueued_at: float | None = None) -> bool:
                del next_enqueued_at
                if self.in_flight is None or self.in_flight.id != item_id:
                    return False
                self.in_flight = None
                self.session.set_steering_queue(self.queue)
                return True

            def abort_steering(self, item_id: str) -> bool:
                if self.in_flight is None or self.in_flight.id != item_id:
                    return False
                self.queue.insert(0, self.in_flight)
                self.in_flight = None
                self.session.set_steering_queue(self.queue)
                return True

            def steering_snapshot(self) -> tuple[UserInputPayload, ...]:
                return tuple(item.input for item in self.queue)

        agent = FakeAgent()
        actor = SimpleNamespace(get_agent=lambda: agent)
        turn_finished = asyncio.Event()

        async def _submit(operation: Any) -> str:
            session.append_history(
                [message.UserMessage(id=operation.id, parts=message.text_parts_from_str(operation.input.text))]
            )
            return cast(str, operation.id)

        runtime_facade = cast(
            Any,
            SimpleNamespace(
                task_manager=_empty_task_manager(),
                session_registry=SimpleNamespace(
                    list_session_actors=lambda: [], get_session_actor=lambda _session_id: actor
                ),
                emit_event=lambda _event: asyncio.sleep(0),
                submit=_submit,
                wait_for=lambda _operation_id: turn_finished.wait(),
            ),
        )
        runtime = HeadlessRuntime(runtime_facade)
        task = asyncio.create_task(runtime._run_one_steering(agent))  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        restored = Session.load_meta(session.id, tmp_path)
        assert [item.id for item in restored.steering_queue] == [queued.id]
        assert [item.id for item in agent.queue] == [queued.id]

    asyncio.run(_test())


def test_restore_acknowledges_persisted_steering_and_keeps_next(isolated_home: Path, tmp_path: Path) -> None:
    del isolated_home

    async def _seed() -> Session:
        first = QueuedUserInput(id="first", input=UserInputPayload(text="first"), enqueued_at=1.0)
        second = QueuedUserInput(id="second", input=UserInputPayload(text="second"), enqueued_at=2.0)
        session = Session.create(work_dir=tmp_path)
        session.spawn_kind = "headless"
        session.steering_queue = [first, second]
        session.ensure_meta_exists()
        session.append_history([message.UserMessage(id=first.id, parts=message.text_parts_from_str("first"))])
        await session.wait_for_flush()
        reloaded = Session.load_meta(session.id, tmp_path)
        reloaded.runtime.completed_input_id = first.id
        reloaded.persist_runtime()
        return session

    session = asyncio.run(_seed())
    runtime = HeadlessRuntime(
        cast(Any, SimpleNamespace(task_manager=_empty_task_manager(), session_registry=SimpleNamespace()))
    )
    runtime.restore_session(session.id, tmp_path)

    restored = Session.load_meta(session.id, tmp_path)
    assert [item.id for item in restored.steering_queue] == ["second"]


class TestChildSessionIndexing:
    def test_child_with_parent_link_is_indexed(self) -> None:
        from klaude_code.app.session_index import load_session_summary_from_meta

        summary = load_session_summary_from_meta(
            {"id": "child1", "work_dir": "/tmp/x", "parent_session_id": "parent1", "agent_type": "finder"},
            fallback_session_id="child1",
        )
        assert summary is not None
        assert summary.parent_session_id == "parent1"
        assert summary.agent_type == "finder"

    def test_legacy_sub_agent_without_parent_link_stays_hidden(self) -> None:
        from klaude_code.app.session_index import load_session_summary_from_meta

        summary = load_session_summary_from_meta(
            {
                "id": "legacy1",
                "work_dir": "/tmp/x",
                "sub_agent_state": {"sub_agent_type": "Task", "sub_agent_desc": "d", "sub_agent_prompt": "p"},
            },
            fallback_session_id="legacy1",
        )
        assert summary is None

    def test_resolve_target_finds_child_summary(self) -> None:
        parent = _summary("aaaa1111")
        child = SessionSummary(
            id="bbbb2222",
            created_at=1.0,
            updated_at=2.0,
            work_dir="/tmp/x",
            title=None,
            user_messages=[],
            messages_count=0,
            model_name=None,
            archived=False,
            todos=[],
            file_change_summary={},
            parent_session_id="aaaa1111",
        )
        resolved = _resolve_target([parent, child], "bbbb")
        assert resolved.id == "bbbb2222"


def test_latched_queue_notifies_once_and_revives_on_activity(tmp_path: Path) -> None:
    """A failed/stopped latch must be visible (one NoticeEvent per episode)
    and must lift on explicit user activity (mark_session_active)."""
    emitted: list[Any] = []

    class FakeAgent:
        def __init__(self) -> None:
            self.session = Session(id="s1", work_dir=tmp_path)

        def peek_next_steering(self) -> UserInputPayload:
            return UserInputPayload(text="queued")

        def steering_count(self) -> int:
            return 1

    actor = SimpleNamespace(get_agent=lambda: FakeAgent())

    async def _emit_event(event: Any) -> None:
        emitted.append(event)

    runtime = cast(
        Any,
        SimpleNamespace(
            task_manager=_empty_task_manager(),
            session_registry=SimpleNamespace(list_session_actors=lambda: [], get_session_actor=lambda _sid: actor),
            emit_event=_emit_event,
        ),
    )
    hr = HeadlessRuntime(runtime)

    async def scenario() -> None:
        from klaude_code.protocol import events

        hr.tracker.restore_failed("s1")
        hr._schedule_steering_drain("s1")  # pyright: ignore[reportPrivateUsage]
        hr._schedule_steering_drain("s1")  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        notices = [e for e in emitted if isinstance(e, events.NoticeEvent)]
        assert len(notices) == 1
        assert "paused" in notices[0].content

        hr.mark_session_active("s1")
        assert not hr.tracker.is_failed("s1")

        # A fresh latch episode notifies again.
        hr.tracker.restore_failed("s1")
        hr._schedule_steering_drain("s1")  # pyright: ignore[reportPrivateUsage]
        await asyncio.sleep(0)
        notices = [e for e in emitted if isinstance(e, events.NoticeEvent)]
        assert len(notices) == 2

    asyncio.run(scenario())


def test_mark_session_active_lifts_kill_latch(tmp_path: Path) -> None:
    """klaude interrupt latches the session; TUI user input must lift it or
    follow-ups queued afterwards never drain."""
    del tmp_path
    runtime = cast(
        Any,
        SimpleNamespace(
            task_manager=_empty_task_manager(),
            session_registry=SimpleNamespace(list_session_actors=lambda: [], get_session_actor=lambda _sid: None),
        ),
    )
    hr = HeadlessRuntime(runtime)
    hr._stopped_sessions.add("s1")  # pyright: ignore[reportPrivateUsage]
    hr.tracker.restore_failed("s1")

    hr.mark_session_active("s1")

    assert "s1" not in hr._stopped_sessions  # pyright: ignore[reportPrivateUsage]
    assert not hr.tracker.is_failed("s1")


def test_recoverable_error_does_not_latch_the_queue() -> None:
    """A retryable mid-turn error (connection blip) must not mark the session
    failed: the task loop continues and the turn still finishes."""
    from klaude_code.protocol import events

    tracker = SessionActivityTracker()
    tracker.consume(events.TaskStartEvent(session_id="s1"))
    tracker.consume(events.ErrorEvent(session_id="s1", error_message="APIConnectionError", can_retry=True))

    assert not tracker.is_failed("s1")


def test_task_finish_cannot_clear_a_fatal_error() -> None:
    from klaude_code.protocol import events

    tracker = SessionActivityTracker()
    tracker.consume(events.TaskStartEvent(session_id="s1"))
    tracker.consume(events.ErrorEvent(session_id="s1", error_message="boom", can_retry=False))
    assert tracker.is_failed("s1")

    tracker.consume(events.TaskFinishEvent(session_id="s1", task_result=""))
    assert tracker.is_failed("s1")

    tracker.consume(events.TaskStartEvent(session_id="s1"))
    assert not tracker.is_failed("s1")


def test_fatal_error_without_task_finish_still_latches() -> None:
    """A fatal error returns before TaskFinishEvent, so the session stays
    failed and the queue holds until the user acts."""
    from klaude_code.protocol import events

    tracker = SessionActivityTracker()
    tracker.consume(events.TaskStartEvent(session_id="s1"))
    tracker.consume(events.ErrorEvent(session_id="s1", error_message="fatal", can_retry=False))

    assert tracker.is_failed("s1")


def test_length_exhaustion_persists_the_live_failed_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.agent.agent import Agent
    from klaude_code.agent.agent_profile import AgentProfile
    from klaude_code.agent.runtime.agent_ops import AgentOperationHandler
    from tests.agent.agent_harness import FakeLLMClient

    async def run() -> None:
        session = Session.create(work_dir=tmp_path)
        session.begin_turn("output-limited-turn")
        client = FakeLLMClient()
        for segment in ("first", "second", "third"):
            client.enqueue(message.AssistantMessage(parts=message.text_parts_from_str(segment), stop_reason="length"))
        agent = Agent(session, AgentProfile(llm_client=client, system_prompt="", tools=[], attachments=[]))
        tracker = SessionActivityTracker()
        emitted: list[events.Event] = []

        async def emit(event: events.Event) -> None:
            tracker.consume(event)
            emitted.append(event)

        handler = object.__new__(AgentOperationHandler)
        monkeypatch.setattr(handler, "_emit_event", emit, raising=False)
        monkeypatch.setattr(handler, "_get_session_actor", lambda _: None, raising=False)
        monkeypatch.setattr(handler, "_remove_task", lambda **_: None, raising=False)
        monkeypatch.setattr(handler, "_schedule_prompt_suggestion", lambda _: None)
        monkeypatch.setattr(handler, "_should_refresh_session_title_during_task", lambda _: True)
        await handler._run_agent_task(agent, UserInputPayload(text="hello"), "task", session.id)
        await session.wait_for_flush()

        assert tracker.is_failed(session.id)
        assert not any(isinstance(event, events.TaskFinishEvent) for event in emitted)
        loaded = Session.load(session.id, tmp_path)
        persisted = loaded.runtime
        assert persisted.last_turn is not None and persisted.last_turn.result == "failed"
        assert persisted.error is not None and "Partial completion" in persisted.error.message
        assert [
            message.join_text_parts(item.parts)
            for item in loaded.conversation_history
            if isinstance(item, message.AssistantMessage)
        ] == ["first", "second", "third"]

    asyncio.run(run())
