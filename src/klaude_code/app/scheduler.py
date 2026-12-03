"""Headless run management: concurrency slots, run queue, and activity tracking.

`klaude run` and later headless turns pass through one persistent slot queue.
Interactive sessions use the same steering drain but do not consume headless
slots.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from klaude_code.agent.runtime.task_manager import TaskManager
from klaude_code.app.runtime_facade import RuntimeFacade
from klaude_code.app.session_index import SessionIndex, SessionSummary, resolve_session_work_dir_fast
from klaude_code.app.session_state import derive_session_status, live_descendant_session_ids
from klaude_code.control.event_bus import EventBus, EventSubscription, detached_context, detached_event_context
from klaude_code.log import DebugType, log_debug, log_info
from klaude_code.protocol import events, message, op
from klaude_code.protocol.background_task import ACTIVE_TASK_STATUSES, BackgroundTaskSnapshot
from klaude_code.protocol.message import QueuedUserInput, UserInputPayload
from klaude_code.protocol.models.session_status import (
    SessionAttention,
    SessionContinuation,
    SessionControl,
    SessionError,
    SessionOwnedTasks,
    SessionRuntimeFacts,
    SessionStatus,
    SessionTurnResult,
)
from klaude_code.protocol.peer import PeerMessage, PeerReceipt, validate_external_message_id
from klaude_code.session.session import Session
from klaude_code.session.store_registry import get_store_for_path

_ACTIVITY_ARG_KEYS = (
    "command",
    "file_path",
    "path",
    "pattern",
    "prompt",
    "description",
    "url",
    "question",
    "skill",
)


def format_tool_call_activity(tool_name: str, arguments: str, *, max_len: int = 80) -> str:
    """Render a tool call as a one-line activity label, e.g. ``Bash: uv run pytest``."""
    detail = ""
    try:
        parsed: Any = json.loads(arguments)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        for key in _ACTIVITY_ARG_KEYS:
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip()
                break
        else:
            detail = json.dumps(parsed, ensure_ascii=False)
    elif arguments:
        detail = arguments
    detail = " ".join(detail.split())
    label = f"{tool_name}: {detail}" if detail else tool_name
    if len(label) > max_len:
        label = label[: max_len - 1] + "…"
    return label


@dataclass
class _SessionActivity:
    current_tool_call: tuple[str, str] | None = None  # (tool_name, arguments)
    failed: bool = False
    interrupted: bool = False
    finished_at: float | None = None


class SessionActivityTracker:
    """Tracks per-session live activity from the event stream.

    - current tool call: last ToolCallEvent, cleared on turn boundaries
    - failed: the last turn *ended* with a fatal ErrorEvent (cleared on the
      next turn). Two invariants from agent/task.py keep this honest:
      ``can_retry=True`` errors continue the task loop, and TaskFinishEvent is
      only reached once that loop completes — every fatal path returns or
      raises before it. A mid-turn error the agent recovered from must not
      leave the session looking failed: that latched the steering queue for
      the rest of the session over a transient connection blip.
    """

    def __init__(self) -> None:
        self._by_session: dict[str, _SessionActivity] = {}

    def _entry(self, session_id: str) -> _SessionActivity:
        entry = self._by_session.get(session_id)
        if entry is None:
            entry = _SessionActivity()
            self._by_session[session_id] = entry
        return entry

    def consume(self, event: events.Event) -> None:
        session_id = event.session_id
        if not session_id or session_id == "__app__":
            return
        if isinstance(event, events.ToolCallEvent):
            entry = self._entry(session_id)
            entry.current_tool_call = (event.tool_name, event.arguments)
            return
        if isinstance(event, events.TaskStartEvent) or (
            isinstance(event, events.UserMessageEvent) and _is_operator_input(event)
        ):
            entry = self._entry(session_id)
            entry.failed = False
            entry.interrupted = False
            entry.current_tool_call = None
            entry.finished_at = None
            return
        if isinstance(event, events.InterruptEvent):
            entry = self._entry(session_id)
            # An Esc that resumes the queue is not a stop: leaving the flag
            # set would block the steering drain this interrupt asked for.
            entry.interrupted = not event.resume_follow_ups
            entry.current_tool_call = None
            entry.finished_at = time.time()
            return
        if isinstance(event, events.TaskFinishEvent):
            entry = self._entry(session_id)
            entry.current_tool_call = None
            entry.finished_at = time.time()
            return
        if isinstance(event, events.ErrorEvent):
            entry = self._entry(session_id)
            if not event.can_retry:
                entry.failed = True
            entry.current_tool_call = None
            entry.finished_at = time.time()

    def current_tool_call(self, session_id: str) -> tuple[str, str] | None:
        entry = self._by_session.get(session_id)
        return entry.current_tool_call if entry is not None else None

    def is_failed(self, session_id: str) -> bool:
        entry = self._by_session.get(session_id)
        return entry.failed if entry is not None else False

    def mark_active(self, session_id: str) -> None:
        entry = self._by_session.get(session_id)
        if entry is not None:
            entry.failed = False
            entry.interrupted = False

    def is_interrupted(self, session_id: str) -> bool:
        entry = self._by_session.get(session_id)
        return entry.interrupted if entry is not None else False

    def restore_failed(self, session_id: str) -> None:
        self._entry(session_id).failed = True


PEER_TURNS_WITHOUT_USER_LIMIT = 3


def _next_queued_input(agent: Any) -> QueuedUserInput | None:
    steering = agent.peek_next_steering_record()
    if steering is not None:
        return steering
    last_turn = agent.session.runtime.last_turn
    if last_turn is not None and last_turn.result == "interrupted":
        return None
    return next(iter(agent.session.follow_up_queue), None)


def _is_agent_peer_input(user_input: UserInputPayload) -> bool:
    return (
        user_input.source == "peer_message"
        and user_input.peer_message is not None
        and user_input.peer_message.sender_session_id is not None
    )


def _is_operator_input(event: events.UserMessageEvent) -> bool:
    """Structured peer messages never confer operator identity."""
    return event.source in (None, "user", "bash_mode")


@dataclass
class QueuedRun:
    session_id: str
    queued: QueuedUserInput
    work_dir: Path
    kind: Literal["turn", "steering"] = "turn"


class HeadlessRuntime:
    """Owns the headless run queue, concurrency slots, and activity tracker."""

    def __init__(
        self,
        runtime: RuntimeFacade,
        *,
        max_running: int = 8,
        index: SessionIndex | None = None,
        task_result_coalesce_seconds: float = 0.5,
    ) -> None:
        self._runtime = runtime
        self._index = index
        self._max_running = max(1, max_running)
        self.tracker = SessionActivityTracker()
        self._running: set[str] = set()
        self._queue: deque[QueuedRun] = deque()
        self._queued_by_id: dict[str, QueuedRun] = {}
        self._watch_tasks: set[asyncio.Task[None]] = set()
        self._launch_handoffs: dict[str, asyncio.Future[Any]] = {}
        self._consumer_task: asyncio.Task[None] | None = None
        self._closing = False
        self._drain_locks: dict[str, asyncio.Lock] = {}
        self._scheduling_locks: dict[str, asyncio.Lock] = {}
        self._peer_recent: dict[tuple[str, str], list[tuple[float, str]]] = {}
        self._stopped_sessions: set[str] = set()
        # Sessions already told (log + NoticeEvent) that their queue is
        # latched; cleared when the latch lifts so the next incident notifies.
        self._drain_latch_noticed: set[str] = set()
        # Sessions with a user turn submitted whose task has not started yet.
        # The registry looks idle in that window; the drain must back off or
        # it would steal the slot and get the user's turn busy-rejected.
        self._turn_starting: dict[str, str] = {}
        # Task deliveries already announced to their owner / already given a wake turn.
        self._signalled_deliveries: set[str] = set()
        self._woken_deliveries: set[str] = set()
        self._task_result_coalesce_seconds = task_result_coalesce_seconds
        self._task_result_timers: dict[str, asyncio.TimerHandle] = {}
        # Owners the user interrupted: reports wait for the user's next message.
        # Unlike the drain latches, history restoration does not lift this.
        self._wake_paused: set[str] = set()
        # Turns started only by other agents' messages since the last user input.
        self._peer_cap_noticed: set[str] = set()
        self._restored_facts: dict[str, SessionRuntimeFacts] = {}
        self._last_status: dict[str, SessionStatus] = {}
        self._durable_pending: set[str] = set()
        self._restoring_steering: set[str] = set()
        self._resumed_result_owners: set[str] = set()
        self._restored_pending_agents: set[str] = set()

    @property
    def max_running(self) -> int:
        return self._max_running

    def start(self, event_bus: EventBus) -> None:
        if self._consumer_task is not None:
            return
        self._closing = False
        self._consumer_task = asyncio.create_task(self._consume_events(event_bus))

    def restore(self, summaries: list[SessionSummary], *, schedule: bool = True) -> None:
        """Restore durable queued turns, steering messages, and failed state."""
        restored: list[QueuedRun] = []
        for summary in summaries:
            work_dir = Path(summary.work_dir)
            session = Session.load_meta(summary.id, work_dir=work_dir)
            active = session.runtime.active_turn
            if active is not None and active.started:
                session.runtime.last_turn = SessionTurnResult(
                    id=active.id, result="interrupted", reason="process_restart"
                )
                session.runtime.active_turn = None
                session.runtime.control = SessionControl(paused=True, reason="process_restart")
                session.persist_runtime()
            queued = session.headless_queued_turn
            if (
                queued is not None
                and queued.id != session.runtime.completed_input_id
                and not (active is not None and active.id == queued.id and not active.started)
                and not session.runtime.control.paused
            ):
                session.runtime.control = SessionControl(paused=True, reason="execution_state_unknown")
                session.persist_runtime()
            if TaskManager.has_durable_agent_results(summary.id, work_dir):
                self._restored_pending_agents.add(summary.id)
                session.runtime.control = SessionControl(paused=True, reason="process_restart")
                session.persist_runtime()
            self._restored_facts[summary.id] = session.runtime
            if session.headless_queued_turn or session.steering_queue or session.follow_up_queue:
                self._durable_pending.add(summary.id)
            if session.runtime.control.paused:
                self._wake_paused.add(summary.id)
            if session.runtime.error is not None:
                self.tracker.restore_failed(summary.id)
            if session.headless_queued_turn is not None:
                queued_turn = session.headless_queued_turn
                if session.runtime.completed_input_id == queued_turn.id:
                    Session.persist_headless_queued_turn(
                        summary.id,
                        work_dir,
                        expected_turn_id=queued_turn.id,
                    )
                    session.headless_queued_turn = None
                elif schedule and not session.runtime.control.paused and session.runtime.error is None:
                    restored.append(
                        QueuedRun(
                            session_id=summary.id,
                            queued=queued_turn,
                            work_dir=work_dir,
                        )
                    )
            while session.steering_queue and session.runtime.completed_input_id == session.steering_queue[0].id:
                session.set_steering_queue(session.steering_queue[1:])
            if (
                schedule
                and session.headless_queued_turn is None
                and (session.steering_queue or session.follow_up_queue)
                and not session.runtime.control.paused
                and session.runtime.error is None
            ):
                if summary.spawn_kind == "headless":
                    restored.append(
                        QueuedRun(
                            session_id=summary.id,
                            queued=(session.steering_queue or session.follow_up_queue)[0],
                            work_dir=work_dir,
                            kind="steering",
                        )
                    )
                else:
                    self._restoring_steering.add(summary.id)
                    task = asyncio.create_task(
                        self._restore_interactive_steering(summary.id, work_dir), context=detached_context()
                    )
                    self._watch_tasks.add(task)
                    task.add_done_callback(self._watch_tasks.discard)
        for entry in sorted(restored, key=lambda item: item.queued.enqueued_at):
            self._enqueue(entry)
        self._pump()

    async def _restore_interactive_steering(self, session_id: str, work_dir: Path) -> None:
        try:
            await self._ensure_agent(session_id, work_dir)
            self._schedule_steering_drain(session_id)
        except Exception as exc:
            log_info(
                f"[headless] could not restore queued input for {session_id[:8]}: {exc}",
                debug_type=DebugType.EXECUTION,
            )
            await self._persist_failed(session_id, failed=True)
        finally:
            self._restoring_steering.discard(session_id)
            await self.publish_statuses(session_id)

    def _status_session(self, session_id: str) -> Session | None:
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is not None:
            return agent.session
        work_dir = resolve_session_work_dir_fast(self._index, Path.home(), session_id)
        return Session.load_meta(session_id, work_dir) if work_dir is not None else None

    def runtime_facts(self, session_id: str, fallback: SessionRuntimeFacts | None = None) -> SessionRuntimeFacts:
        session = self._status_session(session_id)
        if session is not None:
            return session.runtime
        return fallback if fallback is not None else self._restored_facts.get(session_id, SessionRuntimeFacts())

    def continuation(
        self,
        session_id: str,
        *,
        facts: SessionRuntimeFacts | None = None,
        tasks: list[BackgroundTaskSnapshot] | None = None,
    ) -> SessionContinuation:
        facts = facts or self.runtime_facts(session_id)
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        queue = (
            session_id in self._queued_by_id
            or session_id in self._restoring_steering
            or bool(agent is not None and agent.peek_next_steering())
            or bool(agent is not None and agent.session.follow_up_queue and _next_queued_input(agent) is not None)
        )
        if tasks is None:
            tasks = self._runtime.task_manager.session_tasks_snapshot(session_id)
        restored_results = (
            self._runtime.task_manager.has_restored_results(session_id)
            and session_id not in self._resumed_result_owners
        )
        agent_results = any(
            task.ref.kind == "agent"
            and not task.expected_stop
            and not task.output_unavailable
            and (
                task.status in ACTIVE_TASK_STATUSES
                or (task.awaiting_delivery and task.delivery_id not in self._woken_deliveries)
            )
            for task in tasks
        )
        # Unloaded owners have no result-delivery trigger until explicitly resumed.
        agent_results = (agent_results and (agent is not None or restored_results)) or (
            agent is None
            and session_id in self._restored_pending_agents
            and session_id not in self._resumed_result_owners
        )
        triggers: list[Literal["queue", "agent_result"]] = []
        if queue:
            triggers.append("queue")
        if agent_results:
            triggers.append("agent_result")
        blocked: list[str] = []
        if facts.control.paused or session_id in self._wake_paused or session_id in self._stopped_sessions:
            blocked.append(facts.control.reason or "user_interrupt")
        if facts.error is not None or self.tracker.is_failed(session_id):
            blocked.append("execution_failed")
        if restored_results:
            blocked.append("process_restart")
        capped = agent is not None and self._peer_turn_capped(agent)
        if capped and queue and not blocked and not agent_results:
            # The peer cap applies only to queued peers, not an independent result wake.
            blocked.append("peer_turn_limit")
        return SessionContinuation(automatic=bool(triggers) and not blocked, triggers=triggers, blocked_by=blocked)

    def session_status(self, session_id: str, fallback: SessionRuntimeFacts | None = None) -> SessionStatus:
        registry = self._runtime.session_registry
        actor = registry.get_session_actor(session_id)
        snapshot = actor.snapshot() if actor is not None else None
        facts = self.runtime_facts(session_id, fallback)
        attention = [
            SessionAttention(
                kind="needs_input",
                code=request.source,
                source_session_id=request.session_id,
                request_id=request.request_id,
            )
            for target in (session_id, *sorted(live_descendant_session_ids(registry, session_id)))
            if (target_actor := registry.get_session_actor(target)) is not None
            for request in target_actor.pending_requests_snapshot()
        ]
        tasks = self._runtime.task_manager.session_tasks_snapshot(session_id)
        owned = SessionOwnedTasks(
            active_agents=sum(task.ref.kind == "agent" and task.status in ACTIVE_TASK_STATUSES for task in tasks),
            active_shells=sum(task.ref.kind == "shell" and task.status in ACTIVE_TASK_STATUSES for task in tasks),
        )
        continuation = self.continuation(session_id, facts=facts, tasks=tasks)
        # Paused work can be durable without a live actor after restart.
        if facts.control.paused and not continuation.triggers:
            queued = self._durable_queue(session_id)
            if queued:
                continuation.triggers.append("queue")
        return derive_session_status(
            session_id=session_id,
            facts=facts,
            running=self.is_running(session_id)
            or self.turn_start_pending(session_id)
            or bool(snapshot is not None and (snapshot.active_root_task is not None or snapshot.child_task_count)),
            queued=self.is_queued(session_id),
            attention=attention,
            continuation=continuation,
            owned=owned,
        )

    def _durable_queue(self, session_id: str) -> bool:
        session = self._status_session(session_id)
        if session is not None:
            return bool(session.headless_queued_turn or session.steering_queue or session.follow_up_queue)
        return session_id in self._durable_pending

    async def publish_statuses(self, session_id: str) -> None:
        seen: set[str] = set()
        while session_id not in seen:
            seen.add(session_id)
            status = self.session_status(session_id)
            if self._last_status.get(session_id) != status:
                self._last_status[session_id] = status.model_copy(deep=True)
                await self._runtime.emit_event(events.SessionStatusEvent(session_id=session_id, status=status))
            session = self._status_session(session_id)
            if session is None or not session.parent_session_id:
                break
            session_id = session.parent_session_id

    async def aclose(self) -> None:
        self._closing = True
        for timer in self._task_result_timers.values():
            timer.cancel()
        self._task_result_timers.clear()
        tasks = list(self._watch_tasks)
        if self._consumer_task is not None:
            tasks.append(self._consumer_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        self._watch_tasks.clear()
        self._launch_handoffs.clear()
        self._consumer_task = None

    async def _consume_events(self, event_bus: EventBus) -> None:
        subscription: EventSubscription = event_bus.subscribe(None)
        while True:
            async for envelope in subscription:
                event = envelope.event
                if isinstance(event, events.EndEvent):
                    return
                try:
                    await self._consume_one(event)
                except Exception as exc:
                    # This loop is the only holder of every drain trigger on
                    # the process; one bad event must not silently kill queue
                    # draining for all sessions.
                    log_info(
                        f"[headless] event consumer error on {events.event_type_name(event)}: {exc}",
                        debug_type=DebugType.EXECUTION,
                    )
            # Bus dropped this subscriber on overflow; resubscribe.
            log_info("[headless] activity subscription overflowed; resubscribed", debug_type=DebugType.EVENT_BUS)
            subscription = event_bus.subscribe(None)

    async def _consume_one(self, event: events.Event) -> None:
        if isinstance(event, events.SessionStatusEvent):
            return
        self.tracker.consume(event)
        if isinstance(event, events.ErrorEvent) and not event.can_retry:
            # Retryable errors do not end the turn; persisting them made a
            # process restart restore a "failed" session that had succeeded.
            await self._persist_failed(event.session_id, failed=True)
        if isinstance(event, events.TaskStartEvent):
            self._turn_starting.pop(event.session_id, None)
            self._cancel_task_result_timer(event.session_id)
        if isinstance(event, events.InterruptEvent) or (
            isinstance(event, events.OperationAcceptedEvent)
            and event.operation_type
            in {
                op.OperationType.RUN_AGENT.value,
                op.OperationType.STEER_AGENT.value,
                op.OperationType.QUEUE_FOLLOW_UP.value,
                op.OperationType.INTERRUPT.value,
                op.OperationType.STOP_SUB_AGENTS.value,
                op.OperationType.STOP_ALL_TASKS.value,
            }
        ):
            self._cancel_task_result_timer(event.session_id)
        if (
            isinstance(event, events.OperationRejectedEvent)
            or (isinstance(event, events.OperationFinishedEvent) and event.status in ("rejected", "failed"))
        ) and self._turn_starting.get(event.session_id) == event.operation_id:
            self._turn_starting.pop(event.session_id, None)
        if (
            isinstance(event, events.TaskFinishEvent)
            and not self.tracker.is_interrupted(event.session_id)
            and not self.tracker.is_failed(event.session_id)
        ):
            self._schedule_steering_drain(event.session_id)
            # A report that landed after the turn's last boundary still needs a turn.
            if not events.is_cancelled_task_result(event.task_result):
                self._schedule_task_result_wake(event.session_id)
        if isinstance(event, events.InterruptEvent) and not event.resume_follow_ups:
            self._wake_paused.add(event.session_id)
            actor = self._runtime.session_registry.get_session_actor(event.session_id)
            agent = actor.get_agent() if actor is not None else None
            if agent is not None:
                agent.session.runtime.control = SessionControl(paused=True, reason="user_interrupt")
                agent.session.persist_runtime()
        if isinstance(event, events.UserMessageEvent) and _is_operator_input(event):
            self.mark_session_active(event.session_id)
        if isinstance(event, events.BackgroundTasksUpdatedEvent):
            self._on_background_tasks_updated(event)
        # TUI Esc mid-queue: the interrupted turn ends without a
        # drain-triggering TaskFinish, so continue the queue here.
        if isinstance(event, events.InterruptEvent) and event.resume_follow_ups:
            self._schedule_steering_drain(event.session_id)
        # A steering message queued onto an already-idle session (submit
        # raced the turn end) has no TaskFinish coming; drain now.
        if isinstance(event, events.SteeringQueueUpdatedEvent | events.FollowUpQueueChangedEvent) and event.texts:
            self._schedule_steering_drain(event.session_id)
            if self._cancel_task_result_timer(event.session_id):
                self._schedule_task_result_wake(event.session_id)
        # Background operations (away summary, compaction, ...) hold
        # the actor busy without any TaskFinish. A drain that gave up
        # waiting on them must be re-armed when they complete, or a
        # message queued during the window sits pending forever. A failed
        # operation frees the actor the same way; the failed/stopped
        # latches in _schedule_steering_drain keep error loops out.
        if isinstance(event, events.OperationFinishedEvent) and event.status in ("completed", "failed"):
            self._schedule_steering_drain(event.session_id)
            # TaskFinish can precede the actor going idle; by now it is, so retry the wake.
            self._schedule_task_result_wake(event.session_id)
        if isinstance(
            event,
            events.TaskStartEvent
            | events.TaskFinishEvent
            | events.InterruptEvent
            | events.ErrorEvent
            | events.OperationAcceptedEvent
            | events.OperationFinishedEvent
            | events.OperationRejectedEvent
            | events.UserMessageEvent
            | events.UserInteractionRequestEvent
            | events.UserInteractionResolvedEvent
            | events.UserInteractionCancelledEvent
            | events.BackgroundTasksUpdatedEvent
            | events.SteeringQueueUpdatedEvent
            | events.FollowUpQueueChangedEvent,
        ):
            await self.publish_statuses(event.session_id)

    def _on_background_tasks_updated(self, event: events.BackgroundTasksUpdatedEvent) -> None:
        """React to owned tasks that just finished and still await delivery.

        A finish is input for the owner: it ends any wait in a running turn
        (whose next boundary injects the report) and wakes an awaiting owner.
        """
        owner = event.session_id
        fresh = [
            task.delivery_id
            for task in event.tasks
            if task.ref.owner_session_id == owner
            and task.ref.kind == "agent"
            and task.status not in ACTIVE_TASK_STATUSES
            and task.awaiting_delivery
            and not task.expected_stop
            and not task.output_unavailable
            and task.delivery_id not in self._signalled_deliveries
        ]
        if not fresh:
            return
        self._signalled_deliveries.update(fresh)
        actor = self._runtime.session_registry.get_session_actor(owner)
        agent = actor.get_agent() if actor is not None else None
        if agent is not None:
            agent.signal_task_result()
            if actor is not None and actor.snapshot().is_idle:
                self._schedule_task_result_wake(owner, coalesce=True)

    def _cancel_task_result_timer(self, session_id: str) -> bool:
        timer = self._task_result_timers.pop(session_id, None)
        if timer is None:
            return False
        timer.cancel()
        return True

    def _task_result_deadline(self, session_id: str) -> None:
        self._task_result_timers.pop(session_id, None)
        self._schedule_task_result_wake(session_id)

    def _schedule_task_result_wake(self, session_id: str, *, coalesce: bool = False) -> None:
        if self._closing or session_id in self._task_result_timers:
            return
        if coalesce and self._task_result_coalesce_seconds > 0:
            self._task_result_timers[session_id] = asyncio.get_running_loop().call_later(
                self._task_result_coalesce_seconds, self._task_result_deadline, session_id, context=detached_context()
            )
            return
        task = asyncio.create_task(self._wake_for_task_results_logged(session_id), context=detached_context())
        self._watch_tasks.add(task)
        task.add_done_callback(self._watch_tasks.discard)

    async def _wake_for_task_results_logged(self, session_id: str) -> None:
        try:
            await self._wake_for_task_results(session_id)
        except Exception as exc:
            log_info(
                f"[headless] task-result wake aborted session={session_id[:8]}: {exc}",
                debug_type=DebugType.EXECUTION,
            )

    async def _wake_for_task_results(self, session_id: str) -> None:
        """Start a turn that delivers finished task reports to an awaiting owner.

        Each delivery wakes at most once, so a report that cannot be injected
        never loops. A user stop, failure, or Esc pauses the owner: reports
        then wait for the user's next message.
        """
        lock = self._drain_locks.setdefault(session_id, asyncio.Lock())
        scheduling = self._scheduling_locks.setdefault(session_id, asyncio.Lock())
        async with lock, scheduling:
            actor = self._runtime.session_registry.get_session_actor(session_id)
            agent = actor.get_agent() if actor is not None else None
            if actor is None or agent is None or not actor.snapshot().is_idle:
                # A running turn picks the reports up at its next boundary.
                return
            pending = await self._runtime.task_manager.pending_results(session_id, agent.session.work_dir)
            if (
                not actor.snapshot().is_idle
                or self.continuation(session_id).blocked_by
                or session_id in self._task_result_timers
                # A turn that is starting, launching, or queued for a slot delivers the reports itself.
                or self.turn_start_pending(session_id)
                or session_id in self._queued_by_id
                or session_id in self._running
                # Queued steering messages the drain will run carry the reports too; capped peer ones will not.
                or (agent.peek_next_steering() is not None and not self._peer_turn_capped(agent))
                or bool(agent.session.follow_up_queue)
            ):
                return
            # Child agents wake their owner; a finished shell waits for the next turn as before.
            unwoken = [
                task.delivery_id
                for task in pending
                if task.ref.kind == "agent" and task.delivery_id not in self._woken_deliveries
            ]
            if not unwoken:
                return
            self._woken_deliveries.update(unwoken)
            operation = op.ContinueAgentOperation(session_id=session_id)
            self.mark_turn_starting(session_id, operation.id)
            log_info(
                f"[headless] waking {session_id[:8]} for {len(unwoken)} task result(s)",
                debug_type=DebugType.EXECUTION,
            )
            try:
                await self._runtime.submit(operation)
            except BaseException:
                self.clear_turn_starting(session_id, operation.id)
                raise

    def nudge_steering_drain(self, session_id: str) -> None:
        """Kick the drain for a session that may hold a persisted queue.

        Re-arm permitted work after actor rehydration without treating history restoration
        as operator input. Paused and failed queues remain blocked.
        """
        self._schedule_steering_drain(session_id)

    def mark_session_active(self, session_id: str) -> None:
        """Lift the kill/failed latches without scheduling a drain.

        Used right before a user turn submit: the turn's own lifecycle events
        re-arm the drain, and scheduling one here could race the submit for
        the idle slot.
        """
        self._cancel_task_result_timer(session_id)
        self._stopped_sessions.discard(session_id)
        self._wake_paused.discard(session_id)
        self._resumed_result_owners.add(session_id)
        self._peer_cap_noticed.discard(session_id)
        self.tracker.mark_active(session_id)
        self._drain_latch_noticed.discard(session_id)
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is not None:
            agent.session.resume()
            self._restored_facts[session_id] = agent.session.runtime

    def _schedule_steering_drain(self, session_id: str, *, revive: bool = False) -> None:
        if revive:
            self.mark_session_active(session_id)
        if self.continuation(session_id).blocked_by:
            self._notify_drain_latched(session_id)
            return
        self._drain_latch_noticed.discard(session_id)
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if actor is not None and agent is not None and agent.session.spawn_kind == "headless":
            if not actor.snapshot().is_idle:
                return
            queued = _next_queued_input(agent)
            if queued is not None:
                self._enqueue(
                    QueuedRun(
                        session_id=session_id,
                        queued=queued,
                        work_dir=agent.session.work_dir,
                        kind="steering",
                    )
                )
                self._pump()
            return
        # The drain runs another session's turn; never under the trigger's event IDs.
        task = asyncio.create_task(self._drain_steering_logged(session_id), context=detached_context())
        self._watch_tasks.add(task)
        task.add_done_callback(self._watch_tasks.discard)

    async def _drain_steering_logged(self, session_id: str) -> None:
        try:
            await self._drain_steering(session_id)
        except Exception as exc:
            # A drained turn that errors raises out of _start_turn; without
            # this the exception dies unobserved in the fire-and-forget task.
            log_info(
                f"[headless] follow-up drain aborted session={session_id[:8]}: {exc}",
                debug_type=DebugType.EXECUTION,
            )

    def _notify_drain_latched(self, session_id: str) -> None:
        """Surface a latched queue instead of dropping the trigger silently.

        Pre-latch behavior was invisible: the TUI kept showing "N pending"
        with no reason why nothing ran. Logged always; the NoticeEvent tells
        the TUI how to resume. Notified once per latch episode.
        """
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is None or (agent.peek_next_steering() is None and not agent.session.follow_up_queue):
            return
        if session_id in self._drain_latch_noticed:
            return
        self._drain_latch_noticed.add(session_id)
        reason = "session was stopped" if session_id in self._stopped_sessions else "last turn failed"
        log_info(
            f"[headless] follow-up queue latched ({reason}), {agent.steering_count()} pending: {session_id[:8]}",
            debug_type=DebugType.EXECUTION,
        )
        notice = events.NoticeEvent(
            session_id=session_id,
            content=f"Queued messages are paused: {reason}. They resume on your next message.",
            is_error=True,
        )
        task = asyncio.create_task(self._runtime.emit_event(notice), context=detached_context())
        self._watch_tasks.add(task)
        task.add_done_callback(self._watch_tasks.discard)

    async def _drain_steering(self, session_id: str) -> None:
        """Drain queued steering turns on a locally owned session.

        The queue continues here for interactive and headless sessions alike. A
        per-session lock serializes drains: without it two triggers could pop
        concurrently and lose a message to a busy rejection. Mirrors the old
        in-process runner: compact first when over threshold; stop draining
        after an interrupt (kill must keep the session stopped).
        """
        lock = self._drain_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            registry = self._runtime.session_registry
            while True:
                agent = None
                for _ in range(100):
                    actor = registry.get_session_actor(session_id)
                    agent = actor.get_agent() if actor is not None else None
                    if actor is None or agent is None:
                        return
                    if actor.snapshot().is_idle:
                        break
                    # The finish event races the operation teardown; wait it out.
                    await asyncio.sleep(0.05)
                else:
                    # OperationFinished of whatever holds the actor busy
                    # re-arms the drain (see _consume_one).
                    log_info(
                        f"[headless] drain gave up waiting for idle: {session_id[:8]}",
                        debug_type=DebugType.EXECUTION,
                    )
                    return
                if agent is None:
                    return
                if self.continuation(session_id).blocked_by:
                    # A drain scheduled before a stop or failure can wake after it;
                    # the latch decided at scheduling time must hold here too.
                    self._notify_drain_latched(session_id)
                    return
                if self.turn_start_pending(session_id):
                    log_debug(
                        f"[headless] drain skip (turn starting): {session_id[:8]}", debug_type=DebugType.EXECUTION
                    )
                    return
                if _next_queued_input(agent) is None:
                    return

                if not await self._run_one_steering(agent):
                    return

    async def _run_headless_steering(self, entry: QueuedRun) -> None:
        agent = await self._ensure_agent(entry.session_id, entry.work_dir)
        if not self.continuation(entry.session_id).blocked_by:
            await self._run_one_steering(agent)

    async def _run_one_steering(self, agent: Any) -> bool:
        """Reserve a run; the task admits the whole pending batch at its first boundary."""
        session_id = agent.session.id
        queued = _next_queued_input(agent)
        if queued is None:
            return False
        if self.continuation(session_id).blocked_by:
            return False
        if not self._admit_peer_turn(agent):
            return False
        await self._start_turn(session_id, queued.input, turn_id=queued.id, queued_input=True)
        if agent.session.runtime.completed_input_id != queued.id:
            completed = Session.load_meta(session_id, work_dir=agent.session.work_dir).runtime.completed_input_id
            if completed != queued.id:
                return False
            agent.session.runtime.completed_input_id = completed
        return True

    def _peer_turn_capped(self, agent: Any) -> bool:
        """Whether the queue holds only agent messages and their turn budget is spent."""
        if agent.session.runtime.peer_turns < PEER_TURNS_WITHOUT_USER_LIMIT:
            return False
        records: tuple[QueuedUserInput, ...] = agent.steering_records()
        return (
            bool(records)
            and all(_is_agent_peer_input(record.input) for record in records)
            and agent.session.runtime.peer_turns >= PEER_TURNS_WITHOUT_USER_LIMIT
        )

    def _admit_peer_turn(self, agent: Any) -> bool:
        """Cap turns that only other agents' messages start, between user inputs.

        Two agents replying to each other would otherwise keep both busy with
        no one watching. Over the cap the messages stay queued and run with the
        user's next message.
        """
        session_id = agent.session.id
        records: tuple[QueuedUserInput, ...] = agent.steering_records()
        if not records or not all(_is_agent_peer_input(record.input) for record in records):
            return True
        turns = agent.session.runtime.peer_turns
        if self._peer_turn_capped(agent):
            if session_id not in self._peer_cap_noticed:
                self._peer_cap_noticed.add(session_id)
                notice = events.NoticeEvent(
                    session_id=session_id,
                    content=(
                        f"Agent messages paused after {PEER_TURNS_WITHOUT_USER_LIMIT} turns without your input. "
                        "They run with your next message."
                    ),
                )
                task = asyncio.create_task(self._runtime.emit_event(notice), context=detached_context())
                self._watch_tasks.add(task)
                task.add_done_callback(self._watch_tasks.discard)
            return False
        agent.session.runtime.peer_turns = turns + 1
        agent.session.persist_runtime()
        return True

    def mark_turn_starting(self, session_id: str, operation_id: str) -> None:
        """Note that a user turn was submitted but its task is not active yet."""
        self._turn_starting[session_id] = operation_id

    def clear_turn_starting(self, session_id: str, operation_id: str) -> None:
        if self._turn_starting.get(session_id) == operation_id:
            self._turn_starting.pop(session_id, None)

    def turn_start_pending(self, session_id: str) -> bool:
        return session_id in self._turn_starting

    def is_queued(self, session_id: str) -> bool:
        return session_id in self._queued_by_id and session_id not in self._running

    def is_running(self, session_id: str) -> bool:
        return session_id in self._running

    def has_pending(self, session_id: str) -> bool:
        return self.turn_start_pending(session_id) or self.continuation(session_id).automatic

    def has_scheduled_work(self) -> bool:
        return bool(
            self._running
            or self._queue
            or self._task_result_timers
            or any(not task.done() for task in self._watch_tasks)
        )

    def queued_session_ids(self) -> list[str]:
        return [entry.session_id for entry in self._queue]

    def has_live_steering(self, session_id: str) -> bool:
        """True when queued steering messages will start a turn on their own.

        A latched queue (stopped session, failed turn) waits for the user, so
        it does not make the session busy.
        """

        continuation = self.continuation(session_id)
        return continuation.automatic and "queue" in continuation.triggers

    async def spawn(self, *, session_id: str, prompt: UserInputPayload, work_dir: Path) -> str:
        """Start a headless run or queue it. Returns "running" or "queued"."""
        entry = QueuedRun(session_id=session_id, queued=QueuedUserInput(input=prompt), work_dir=work_dir)
        await asyncio.to_thread(
            Session.persist_headless_queued_turn,
            session_id,
            work_dir,
            queued_turn=entry.queued,
        )
        self._enqueue(entry)
        self._stopped_sessions.discard(session_id)
        self._pump()
        return "running" if session_id in self._running else "queued"

    async def send(
        self,
        *,
        session_id: str,
        prompt: UserInputPayload,
        work_dir: Path,
    ) -> str:
        """Persist and schedule an idle turn, or append behind existing steering messages."""
        self._cancel_task_result_timer(session_id)
        lock = self._scheduling_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            handoff = self._launch_handoffs.get(session_id)
            if session_id in self._running and handoff is not None:
                await asyncio.shield(handoff)
            await self._ensure_agent(session_id, work_dir)
            if prompt.source in (None, "user", "bash_mode"):
                self.mark_session_active(session_id)
            return await self._send_locked(session_id=session_id, prompt=prompt, work_dir=work_dir)

    async def deliver_peer(
        self, peer: PeerMessage, work_dir: Path, *, expected_operation_id: str | None = None
    ) -> PeerReceipt:
        validate_external_message_id(peer.id)
        # Delivery runs inside the sender's turn; the recipient's events must not carry its IDs.
        with detached_event_context():
            return await self._deliver_peer_locked(peer, work_dir, expected_operation_id=expected_operation_id)

    async def _deliver_peer_locked(
        self, peer: PeerMessage, work_dir: Path, *, expected_operation_id: str | None
    ) -> PeerReceipt:
        lock = self._scheduling_locks.setdefault(peer.recipient, asyncio.Lock())
        async with lock:
            handoff = self._launch_handoffs.get(peer.recipient)
            if peer.recipient in self._running and handoff is not None:
                await asyncio.shield(handoff)
            agent = await self._ensure_agent(peer.recipient, work_dir)
            if any(item.id == peer.id and item.input.peer_message != peer for item in agent.steering_records()):
                raise ValueError("Peer message ID already belongs to different content or sender")
            pending = agent.steering_snapshot()
            history = agent.session.conversation_history
            if any(
                isinstance(item, message.UserMessage) and item.id == peer.id and item.peer_message != peer
                for item in history
            ):
                raise ValueError("Peer message ID already belongs to different content or sender")
            known = [item.peer_message for item in history if isinstance(item, message.UserMessage)]
            known.extend(item.peer_message for item in pending)
            for previous in known:
                if previous is not None and previous.id == peer.id:
                    if previous != peer:
                        raise ValueError("Peer message ID already belongs to different content or sender")
                    await asyncio.shield(agent.session.wait_for_flush())
                    if expected_operation_id is None and any(
                        item.peer_message == peer for item in agent.steering_snapshot()
                    ):
                        self._schedule_steering_drain(peer.recipient)
                    return PeerReceipt(message_id=peer.id, target=peer.recipient)

            # Rewound/retracted inputs still reserve their transport IDs.
            previous_input = await asyncio.to_thread(
                get_store_for_path(work_dir).find_user_message, peer.recipient, peer.id
            )
            if previous_input is not None:
                if previous_input.peer_message != peer:
                    raise ValueError("Peer message ID already belongs to different content or sender")
                return PeerReceipt(message_id=peer.id, target=peer.recipient)
            pending = agent.steering_snapshot()
            peer_pending = [item for item in pending if item.source == "peer_message"]
            if len(peer_pending) >= 50:
                raise ValueError("Peer queue is full (50 pending messages); batch or wait")
            now = time.monotonic()
            self._peer_recent = {
                pair: fresh
                for pair, items in self._peer_recent.items()
                if (fresh := [(stamp, body) for stamp, body in items if now - stamp < 10])
            }
            recent = self._peer_recent
            key = (peer.sender_session_id or "external", peer.recipient)
            entries = [(stamp, body) for stamp, body in recent.get(key, []) if now - stamp < 10]
            if any(body == peer.body for _, body in entries):
                raise ValueError("Duplicate peer message in short window; not accepted")
            if len(entries) >= 10:
                raise ValueError("Peer message rate limit (10 per sender/recipient in 10 seconds)")
            if expected_operation_id is not None:
                actor = self._runtime.session_registry.get_session_actor(peer.recipient)
                active = actor.snapshot().active_root_task if actor is not None else None
                if (
                    peer.recipient in self._stopped_sessions
                    or active is None
                    or active.operation_id != expected_operation_id
                ):
                    raise ValueError("Selected child operation is no longer running; message not sent")
            from_parent = (
                peer.sender_session_id is not None and peer.sender_session_id == agent.session.parent_session_id
            )
            flush_results = self._cancel_task_result_timer(peer.recipient)
            agent.steer(
                UserInputPayload(
                    text=peer.input_text(from_parent=from_parent), source="peer_message", peer_message=peer
                )
            )
            recent[key] = [*entries, (now, peer.body)]
            await asyncio.shield(agent.session.wait_for_flush())
            self._schedule_steering_drain(peer.recipient)
            if flush_results:
                self._schedule_task_result_wake(peer.recipient)
            return PeerReceipt(message_id=peer.id, target=peer.recipient)

    async def _send_locked(
        self,
        *,
        session_id: str,
        prompt: UserInputPayload,
        work_dir: Path,
    ) -> str:
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        busy = (
            session_id in self._running
            or session_id in self._queued_by_id
            or self.turn_start_pending(session_id)
            or (actor is not None and not actor.snapshot().is_idle)
            or bool(self.continuation(session_id).blocked_by)
        )
        if busy and agent is None and session_id in self._running:
            handoff = self._launch_handoffs.get(session_id)
            if handoff is None:
                raise RuntimeError(f"missing launch handoff for running session {session_id}")
            # A cancelled request must not cancel the launch handoff shared by
            # other requests and the launch task itself.
            agent = await asyncio.shield(handoff)
            actor = self._runtime.session_registry.get_session_actor(session_id)
            registered_agent = actor.get_agent() if actor is not None else None
            if registered_agent is None or registered_agent is not agent:
                raise RuntimeError(f"initialized agent is unavailable for session {session_id}")
        busy = (
            session_id in self._running
            or session_id in self._queued_by_id
            or self.turn_start_pending(session_id)
            or (actor is not None and not actor.snapshot().is_idle)
            or bool(self.continuation(session_id).blocked_by)
        )
        has_steering = agent is not None and agent.peek_next_steering() is not None
        session = agent.session if agent is not None else Session.load_meta(session_id, work_dir=work_dir)
        if session.spawn_kind != "headless":
            if busy or has_steering:
                operation_id = await self._runtime.submit(op.SteerAgentOperation(session_id=session_id, input=prompt))
                await self._runtime.wait_for(operation_id)
                self._schedule_steering_drain(session_id)
                return "queued"
            await self._ensure_agent(session_id, work_dir)
            await self._runtime.emit_event(
                events.UserMessageEvent(
                    content=prompt.text,
                    session_id=session_id,
                    images=prompt.images,
                    source=prompt.source,
                    peer_message=prompt.peer_message,
                    shell_tasks=prompt.shell_tasks,
                )
            )
            run = op.RunAgentOperation(session_id=session_id, input=prompt)
            self.mark_turn_starting(session_id, run.id)
            try:
                await self._runtime.submit(run)
            except BaseException:
                self.clear_turn_starting(session_id, run.id)
                raise
            return "started"
        if busy or has_steering:
            operation_id = await self._runtime.submit(op.SteerAgentOperation(session_id=session_id, input=prompt))
            await self._runtime.wait_for(operation_id)
            self._schedule_steering_drain(session_id)
            return "queued"
        entry = QueuedRun(session_id=session_id, queued=QueuedUserInput(input=prompt), work_dir=work_dir)
        await asyncio.to_thread(
            Session.persist_headless_queued_turn,
            session_id,
            work_dir,
            queued_turn=entry.queued,
        )
        self._enqueue(entry)
        self._pump()
        return "started" if session_id in self._running else "queued"

    async def steer(
        self,
        *,
        session_id: str,
        prompt: UserInputPayload,
        work_dir: Path,
    ) -> str:
        """Compatibility alias: steering never interrupts the active run."""
        return await self.send(session_id=session_id, prompt=prompt, work_dir=work_dir)

    def _enqueue(self, entry: QueuedRun) -> None:
        if entry.session_id in self._queued_by_id:
            return
        self._queue.append(entry)
        self._queued_by_id[entry.session_id] = entry

    async def prepare_interrupt(self, session_id: str, work_dir: Path) -> bool:
        """Cancel pending work and prevent a running launch from pumping it again."""
        self._cancel_task_result_timer(session_id)
        lock = self._scheduling_locks.setdefault(session_id, asyncio.Lock())
        async with lock:
            self._stopped_sessions.add(session_id)
            cancelled = await self._cancel_queued_locked(session_id)
            actor = self._runtime.session_registry.get_session_actor(session_id)
            agent = actor.get_agent() if actor is not None else None
            session = agent.session if agent is not None else Session.load_meta(session_id, work_dir=work_dir)
            queued = session.headless_queued_turn
            if queued is not None:
                persisted = await asyncio.to_thread(
                    Session.persist_headless_queued_turn,
                    session_id,
                    work_dir,
                    expected_turn_id=queued.id,
                )
                if not persisted:
                    remaining = Session.load_meta(session_id, work_dir=work_dir).headless_queued_turn
                    if remaining is not None and remaining.id == queued.id:
                        raise RuntimeError(f"Failed to cancel persisted input for session {session_id}")
                if session.headless_queued_turn is not None and session.headless_queued_turn.id == queued.id:
                    session.headless_queued_turn = None
                cancelled = True
            if agent is not None:
                if agent.peek_next_steering() is not None or agent.session.follow_up_queue:
                    cancelled = True
                agent.pop_all_steering()
                agent.pop_all_follow_up()
                await self._runtime.emit_event(events.FollowUpQueueChangedEvent(session_id=session_id, texts=[]))
                await self._runtime.emit_event(
                    events.SteeringQueueUpdatedEvent(
                        session_id=session_id, texts=[item.text for item in agent.steering_snapshot()]
                    )
                )
            else:
                if session.steering_queue or session.follow_up_queue:
                    cancelled = True
                session.set_steering_queue([])
                session.set_follow_up_queue([])
            if session_id in self._running or (actor is not None and not actor.snapshot().is_idle):
                self._stopped_sessions.add(session_id)
            return cancelled

    async def _cancel_queued_locked(self, session_id: str) -> bool:
        entry = self._queued_by_id.pop(session_id, None)
        if entry is None:
            return False
        with contextlib.suppress(ValueError):
            self._queue.remove(entry)
        if entry.kind != "steering":
            await asyncio.to_thread(
                Session.persist_headless_queued_turn,
                session_id,
                entry.work_dir,
                expected_turn_id=entry.queued.id,
            )
        else:
            actor = self._runtime.session_registry.get_session_actor(session_id)
            agent = actor.get_agent() if actor is not None else None
            if agent is not None:
                agent.pop_all_steering()
                agent.pop_all_follow_up()
            else:
                session = Session.load_meta(session_id, work_dir=entry.work_dir)
                session.set_steering_queue([])
                session.set_follow_up_queue([])
        if session_id in self._running:
            self._stopped_sessions.add(session_id)
        return True

    async def _launch(self, entry: QueuedRun) -> None:
        session_id = entry.session_id
        handoff = self._launch_handoffs.get(session_id)
        try:
            agent = await self._ensure_agent(session_id, entry.work_dir)
            if self.continuation(session_id).blocked_by:
                if session_id in self._stopped_sessions and entry.kind == "turn":
                    agent.session.finish_turn("interrupted", reason="user_interrupt")
                    Session.persist_headless_queued_turn(session_id, entry.work_dir, expected_turn_id=entry.queued.id)
                    agent.session.headless_queued_turn = None
                return
            if entry.kind == "steering":
                await self._run_headless_steering(entry)
                return
            await self._start_turn(
                session_id,
                entry.queued.input,
                turn_id=entry.queued.id,
                clear_queued_work_dir=entry.work_dir,
            )
        except asyncio.CancelledError:
            if handoff is not None and not handoff.done():
                handoff.cancel()
            raise
        except Exception as exc:
            if handoff is not None and not handoff.done():
                handoff.set_exception(exc)
            await self._persist_failed(session_id, failed=True)
            raise
        finally:
            if handoff is not None and not handoff.done():
                handoff.set_exception(RuntimeError(f"launch ended before session {session_id} accepted a turn"))
            if self._launch_handoffs.get(session_id) is handoff:
                self._launch_handoffs.pop(session_id, None)
            self._running.discard(session_id)
            actor = self._runtime.session_registry.get_session_actor(session_id)
            agent = actor.get_agent() if actor is not None else None
            queued = _next_queued_input(agent) if agent is not None else None
            if self.continuation(session_id).blocked_by:
                queued = None
            if queued is not None:
                self._enqueue(
                    QueuedRun(
                        session_id=session_id,
                        queued=queued,
                        work_dir=entry.work_dir,
                        kind="steering",
                    )
                )
            self._pump()

            await self.publish_statuses(session_id)

    async def _ensure_agent(self, session_id: str, work_dir: Path) -> Any:
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is None:
            await self._runtime.submit_and_wait(
                op.InitAgentOperation(
                    session_id=session_id,
                    work_dir=work_dir,
                    defer_welcome_context=True,
                    defer_replay=True,
                )
            )
            actor = self._runtime.session_registry.get_session_actor(session_id)
            agent = actor.get_agent() if actor is not None else None
        if agent is None:
            raise RuntimeError(f"failed to initialize headless session {session_id}")
        return agent

    async def _start_turn(
        self,
        session_id: str,
        prompt: UserInputPayload,
        *,
        turn_id: str,
        clear_queued_work_dir: Path | None = None,
        queued_input: bool = False,
    ) -> None:
        await self._persist_failed(session_id, failed=False)
        if not queued_input:
            await self._runtime.emit_event(
                events.UserMessageEvent(
                    content=prompt.text,
                    session_id=session_id,
                    images=prompt.images,
                    source=prompt.source,
                    shell_tasks=prompt.shell_tasks,
                )
            )
        operation_id = await self._runtime.submit(
            op.RunAgentOperation(
                id=turn_id,
                session_id=session_id,
                input=prompt,
                queued_input=queued_input,
            )
        )
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is None:
            raise RuntimeError(f"agent disappeared while submitting turn {turn_id}")
        self._complete_launch_handoff(session_id, agent)
        operation_status = await self._runtime.wait_for(operation_id)
        if operation_status in ("failed", "rejected"):
            raise RuntimeError(f"headless turn {operation_status} before completion: {turn_id}")
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is None:
            raise RuntimeError(f"agent disappeared while starting turn {turn_id}")
        await asyncio.shield(agent.session.wait_for_flush())
        agent.session.runtime.completed_input_id = turn_id
        completed_persisted = agent.session.persist_runtime()
        if not completed_persisted:
            raise RuntimeError(f"failed to persist headless turn completion: {turn_id}")
        if clear_queued_work_dir is not None:
            lock = self._scheduling_locks.setdefault(session_id, asyncio.Lock())
            async with lock:
                cleared = await asyncio.to_thread(
                    Session.persist_headless_queued_turn,
                    session_id,
                    clear_queued_work_dir,
                    expected_turn_id=turn_id,
                )
                if (
                    cleared
                    and agent.session.headless_queued_turn is not None
                    and agent.session.headless_queued_turn.id == turn_id
                ):
                    agent.session.headless_queued_turn = None
        if self.tracker.is_failed(session_id):
            raise RuntimeError(f"headless turn failed: {turn_id}")

    async def _persist_failed(self, session_id: str, *, failed: bool) -> None:
        actor = self._runtime.session_registry.get_session_actor(session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is None:
            return
        if failed:
            if agent.session.runtime.error is None:
                agent.session.runtime.error = SessionError(message="Execution failed.")
        else:
            agent.session.runtime.error = None
        agent.session.persist_runtime()

    def _pump(self) -> None:
        if self._closing:
            return
        attempts = len(self._queue)
        while self._queue and len(self._running) < self._max_running and attempts > 0:
            entry = self._queue.popleft()
            attempts -= 1
            if entry.session_id not in self._queued_by_id:
                continue  # cancelled while queued
            if entry.session_id in self._running:
                self._queue.append(entry)
                continue
            if self.continuation(entry.session_id).blocked_by:
                self._queue.append(entry)
                continue
            self._queued_by_id.pop(entry.session_id, None)
            # Reserve before creating the task. Otherwise this loop starts the
            # whole queue before any _launch coroutine can update _running.
            self._running.add(entry.session_id)
            handoff = asyncio.get_running_loop().create_future()
            handoff.add_done_callback(self._consume_handoff_exception)
            self._launch_handoffs[entry.session_id] = handoff
            launch_task = asyncio.create_task(self._launch_logged(entry), context=detached_context())
            self._watch_tasks.add(launch_task)
            launch_task.add_done_callback(self._watch_tasks.discard)

    async def control_session(
        self, session_id: str, work_dir: Path, *, action: Literal["resume", "dismiss"]
    ) -> SessionStatus:
        agent = await self._ensure_agent(session_id, work_dir)
        if action == "dismiss" and agent.session.runtime.error is None and not self.tracker.is_failed(session_id):
            return self.session_status(session_id)
        if action == "resume":
            self.mark_session_active(session_id)
            queued = Session.load_meta(session_id, work_dir).headless_queued_turn
            agent.session.headless_queued_turn = queued
            if queued is not None and queued.id == agent.session.runtime.completed_input_id:
                Session.persist_headless_queued_turn(session_id, work_dir, expected_turn_id=queued.id)
                agent.session.headless_queued_turn = queued = None
            actor = self._runtime.session_registry.get_session_actor(session_id)
            busy = (
                self.is_running(session_id)
                or self.turn_start_pending(session_id)
                or (actor is not None and actor.snapshot().active_root_task is not None)
            )
            if queued is not None and not busy:
                self._enqueue(QueuedRun(session_id=session_id, queued=queued, work_dir=work_dir))
                self._pump()
            else:
                if agent.peek_next_steering() is not None or agent.session.follow_up_queue:
                    self._schedule_steering_drain(session_id)
                self._schedule_task_result_wake(session_id)
        else:
            agent.session.runtime.error = None
            self.tracker.mark_active(session_id)
            # Dismissing an error is not permission to run its accumulated work.
            if self.continuation(session_id).triggers:
                agent.session.runtime.control = SessionControl(paused=True, reason="dismissed_error")
                self._wake_paused.add(session_id)
            agent.session.persist_runtime()
        await self.publish_statuses(session_id)
        return self.session_status(session_id)

    @staticmethod
    def _consume_handoff_exception(handoff: asyncio.Future[Any]) -> None:
        """Retrieve unobserved launch failures without changing await behavior."""
        if not handoff.cancelled():
            handoff.exception()

    def _complete_launch_handoff(self, session_id: str, agent: Any) -> None:
        handoff = self._launch_handoffs.get(session_id)
        if handoff is not None and not handoff.done():
            handoff.set_result(agent)

    async def _launch_logged(self, entry: QueuedRun) -> None:
        try:
            await self._launch(entry)
        except Exception as exc:
            log_info(
                f"[headless] queued launch failed session={entry.session_id}: {exc}",
                debug_type=DebugType.EXECUTION,
            )
