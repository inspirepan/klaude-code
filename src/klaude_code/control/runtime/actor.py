from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from klaude_code.control.event_bus import detached_context
from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import events, llm_param, op, user_interaction
from klaude_code.protocol.user_interaction import PendingUserInteractionRequest

if TYPE_CHECKING:
    from klaude_code.agent.agent import Agent
    from klaude_code.agent.runtime.llm import LLMClients


@dataclass(frozen=True)
class _StopSignal:
    pass


_STOP_SIGNAL = _StopSignal()


def _empty_sub_agent_models() -> dict[str, str | None]:
    return {}


def _empty_child_task_ids() -> set[str]:
    return set()


def _empty_pending_requests() -> dict[str, _PendingInteractionState]:
    return {}


def _empty_task_handles() -> dict[str, RuntimeTaskHandle]:
    return {}


def _empty_operation_task_ids() -> dict[str, str]:
    return {}


@dataclass(frozen=True)
class RootTaskState:
    operation_id: str
    task_id: str
    kind: str


@dataclass
class _PendingInteractionState:
    request: PendingUserInteractionRequest
    future: asyncio.Future[user_interaction.UserInteractionResponse]


@dataclass
class RuntimeTaskHandle:
    task_id: str
    operation_id: str
    task: asyncio.Task[None]


@dataclass
class SessionConfig:
    model_name: str | None = None
    thinking: llm_param.Thinking | None = None
    compact_model: str | None = None
    sub_agent_models: dict[str, str | None] = field(default_factory=_empty_sub_agent_models)


@dataclass
class SessionState:
    active_root_task: RootTaskState | None = None
    child_task_ids: set[str] = field(default_factory=_empty_child_task_ids)
    pending_requests: dict[str, _PendingInteractionState] = field(default_factory=_empty_pending_requests)
    task_handles: dict[str, RuntimeTaskHandle] = field(default_factory=_empty_task_handles)
    operation_task_ids: dict[str, str] = field(default_factory=_empty_operation_task_ids)
    agent: Agent | None = None
    llm_clients: LLMClients | None = None
    pending_model_fallback_warn: events.FallbackModelConfigWarnEvent | None = None
    config: SessionConfig = field(default_factory=SessionConfig)
    idle_since_monotonic: float | None = None
    control_burst_count: int = 0


@dataclass(frozen=True)
class SessionActorSnapshot:
    session_id: str
    active_root_task: RootTaskState | None
    child_task_count: int
    pending_request_count: int
    is_idle: bool
    config: SessionConfig


class SessionActor:
    def __init__(
        self,
        *,
        session_id: str,
        handle_operation: Callable[[op.Operation], Awaitable[None]],
        reject_operation: Callable[[op.Operation, str | None], Awaitable[None]],
        control_burst_quota: int = 8,
    ) -> None:
        self.session_id = session_id
        self.control_mailbox: asyncio.Queue[op.Operation | _StopSignal] = asyncio.Queue()
        self.normal_mailbox: asyncio.Queue[op.Operation] = asyncio.Queue()
        self._handle_operation = handle_operation
        self._reject_operation = reject_operation
        self._state = SessionState(idle_since_monotonic=time.monotonic())
        self._lifecycle_pins: set[str] = set()
        self._control_burst_quota = control_burst_quota
        self._prefetched_control: op.Operation | _StopSignal | None = None
        self._prefetched_normal: op.Operation | None = None
        self._run_generation = 0
        self._work_generation = 0
        self._task_admission_blocks = 0
        self._reserved_root: str | None = None
        self._queued_run_generations: dict[str, int] = {}
        self._queued_work_generations: dict[str, int] = {}
        self._cancelled_run_ids: set[str] = set()
        # An actor outlives whoever created it first; its events never inherit that caller's IDs.
        self._worker_task: asyncio.Task[None] = asyncio.create_task(self._run_loop(), context=detached_context())

    async def enqueue(self, operation: op.Operation) -> None:
        self._mark_active()
        self.prepare_operation(operation)
        if _is_control_operation(operation):
            await self.control_mailbox.put(operation)
            return
        await self.normal_mailbox.put(operation)

    def prepare_operation(self, operation: op.Operation) -> None:
        """Capture admission before publishing acceptance can yield to a stop."""
        if isinstance(
            operation,
            op.RunAgentOperation | op.ContinueAgentOperation | op.SteerAgentOperation | op.QueueFollowUpOperation,
        ):
            self._queued_run_generations.setdefault(operation.id, self._run_generation)
        if _starts_session_work(operation):
            self._queued_work_generations.setdefault(operation.id, self._work_generation)
            if self._task_admission_blocks or self._root_admission_reserved(operation):
                self._cancelled_run_ids.add(operation.id)

    @contextlib.contextmanager
    def reserve_root_admission(self, operation_id: str) -> Iterator[None]:
        """Keep the child actor and its root slot reserved through collection."""
        self._reserved_root = operation_id
        self.set_lifecycle_pin(operation_id, True)
        self._mark_active()
        try:
            yield
        finally:
            self._reserved_root = None
            self.set_lifecycle_pin(operation_id, False)
            self._refresh_idle_since()

    def _root_admission_reserved(self, operation: op.Operation) -> bool:
        return self._reserved_root not in (None, operation.id) and _is_root_operation(operation)

    def cancel_queued_runs(self) -> None:
        """Invalidate queued runs, including an operation prefetched by the worker."""
        self._run_generation += 1

    @contextlib.contextmanager
    def block_task_admission(self) -> Iterator[None]:
        """Invalidate pending work and reject new work throughout teardown."""
        self._task_admission_blocks += 1
        self._work_generation += 1
        try:
            yield
        finally:
            self._work_generation += 1
            self._task_admission_blocks -= 1

    def cancel_queued_run(self, operation_id: str) -> None:
        # Admission may still be publishing acceptance before enqueue().
        self._cancelled_run_ids.add(operation_id)

    def run_was_cancelled(self, operation_id: str) -> bool:
        return operation_id in self._cancelled_run_ids

    async def run_control_preemptive(self, operation: op.Operation) -> None:
        if not _is_control_operation(operation):
            raise RuntimeError("preemptive execution only supports control operations")
        self._mark_active()
        await self._handle_operation(operation)

    async def stop(self) -> None:
        self.cancel_pending_interactions()
        tasks_to_await: list[asyncio.Task[None]] = []
        for _, task in self.cancel_active_tasks():
            if not task.done():
                task.cancel()
                tasks_to_await.append(task)
        if self._state.agent is not None:
            await self._state.agent.stop_cache_warming()
        if tasks_to_await:
            await asyncio.gather(*tasks_to_await, return_exceptions=True)

        await self.control_mailbox.put(_STOP_SIGNAL)
        await self._worker_task

        # The worker owns prefetched items until it exits. Clearing them while
        # _next_item is selecting between both mailboxes can make it execute an
        # item that shutdown already acknowledged with task_done().
        if self._prefetched_control is not None:
            self._prefetched_control = None
            self.control_mailbox.task_done()
        if self._prefetched_normal is not None:
            self._prefetched_normal = None
            self.normal_mailbox.task_done()

        while True:
            try:
                _ = self.control_mailbox.get_nowait()
                self.control_mailbox.task_done()
            except asyncio.QueueEmpty:
                break
        while True:
            try:
                _ = self.normal_mailbox.get_nowait()
                self.normal_mailbox.task_done()
            except asyncio.QueueEmpty:
                break

        self.clear_execution_state()

    def set_agent(self, agent: Agent) -> None:
        self._state.agent = agent
        self._mark_active()

    def set_lifecycle_pin(self, pin_id: str, active: bool) -> None:
        if active:
            self._lifecycle_pins.add(pin_id)
        else:
            self._lifecycle_pins.discard(pin_id)

    def has_lifecycle_pins(self) -> bool:
        return bool(self._lifecycle_pins)

    def get_agent(self) -> Agent | None:
        return self._state.agent

    def set_llm_clients(self, llm_clients: LLMClients) -> None:
        self._state.llm_clients = llm_clients
        self._mark_active()

    def get_llm_clients(self) -> LLMClients | None:
        return self._state.llm_clients

    def set_pending_model_fallback_warn(self, event: events.FallbackModelConfigWarnEvent) -> None:
        self._state.pending_model_fallback_warn = event

    def consume_pending_model_fallback_warn(self) -> events.FallbackModelConfigWarnEvent | None:
        event = self._state.pending_model_fallback_warn
        self._state.pending_model_fallback_warn = None
        return event

    def clear_execution_state(self) -> None:
        self._state.agent = None
        self._state.llm_clients = None
        self._state.pending_model_fallback_warn = None
        self._state.task_handles.clear()
        self._state.operation_task_ids.clear()
        self._refresh_idle_since()

    def register_task(self, *, operation_id: str, task_id: str, task: asyncio.Task[None]) -> None:
        self._state.task_handles[task_id] = RuntimeTaskHandle(task_id=task_id, operation_id=operation_id, task=task)
        self._state.operation_task_ids[operation_id] = task_id
        self._mark_active()

    def get_active_task(self, operation_id: str) -> RuntimeTaskHandle | None:
        task_id = self._state.operation_task_ids.get(operation_id)
        if task_id is None:
            return None
        return self._state.task_handles.get(task_id)

    def list_active_tasks(self) -> list[RuntimeTaskHandle]:
        return list(self._state.task_handles.values())

    def remove_task(self, task_id: str) -> None:
        handle = self._state.task_handles.pop(task_id, None)
        if handle is not None:
            current_task_id = self._state.operation_task_ids.get(handle.operation_id)
            if current_task_id == task_id:
                self._state.operation_task_ids.pop(handle.operation_id, None)
        active = self._state.active_root_task
        if active is not None and active.task_id == task_id:
            self._state.active_root_task = None
        self._refresh_idle_since()

    def cancel_active_tasks(self) -> list[tuple[str, asyncio.Task[None]]]:
        tasks_to_cancel: list[tuple[str, asyncio.Task[None]]] = []
        for task_id, handle in list(self._state.task_handles.items()):
            if handle.task.done():
                self.remove_task(task_id)
                continue
            tasks_to_cancel.append((task_id, handle.task))
        return tasks_to_cancel

    def open_pending_interaction(
        self,
        request: PendingUserInteractionRequest,
    ) -> asyncio.Future[user_interaction.UserInteractionResponse]:
        request_id = request.request_id
        if request_id in self._state.pending_requests:
            raise RuntimeError(f"Duplicate user interaction request id: {request_id}")

        loop = asyncio.get_running_loop()
        future: asyncio.Future[user_interaction.UserInteractionResponse] = loop.create_future()
        self._state.pending_requests[request_id] = _PendingInteractionState(request=request, future=future)

        def _on_done(_future: asyncio.Future[user_interaction.UserInteractionResponse]) -> None:
            self._finalize_pending_request(request_id)

        future.add_done_callback(_on_done)
        self._mark_active()
        return future

    def resolve_pending_interaction(
        self,
        *,
        request_id: str,
        session_id: str,
        response: user_interaction.UserInteractionResponse,
    ) -> None:
        pending = self._state.pending_requests.get(request_id)
        if pending is None or pending.future.done():
            raise user_interaction.StaleUserInteractionError("No pending user interaction")
        if pending.request.session_id != session_id:
            raise ValueError("Session mismatch for pending user interaction")
        if response.status == "submitted" and response.payload is None:
            raise ValueError("Submitted response must include payload")

        if not pending.future.done():
            pending.future.set_result(response)
        # Eagerly finalize so the snapshot is immediately up-to-date.
        # The future's done callback (_on_done) is idempotent and will no-op.
        self._finalize_pending_request(request_id)

    def cancel_pending_interactions(self) -> list[PendingUserInteractionRequest]:
        cancelled: list[PendingUserInteractionRequest] = []
        for request_id, pending in list(self._state.pending_requests.items()):
            cancelled.append(pending.request)
            if not pending.future.done():
                pending.future.cancel()
            self._finalize_pending_request(request_id)
        return cancelled

    # -- Operation lifecycle --

    def mark_operation_completed(self, operation_id: str) -> None:
        self._cancelled_run_ids.discard(operation_id)
        active = self._state.active_root_task
        if active is not None and active.operation_id == operation_id:
            self._state.active_root_task = None
        self._refresh_idle_since()

    def bind_root_task(self, *, operation_id: str, task_id: str) -> None:
        active = self._state.active_root_task
        if active is None or active.operation_id != operation_id:
            return
        self._state.active_root_task = RootTaskState(
            operation_id=active.operation_id, task_id=task_id, kind=active.kind
        )

    def mark_child_task_started(self, task_id: str) -> None:
        self._state.child_task_ids.add(task_id)
        self._mark_active()

    def mark_child_task_completed(self, task_id: str) -> None:
        self._state.child_task_ids.discard(task_id)
        self._refresh_idle_since()

    def pending_request_count(self) -> int:
        return len(self._state.pending_requests)

    def pending_requests_snapshot(self) -> list[PendingUserInteractionRequest]:
        return [pending.request for pending in self._state.pending_requests.values()]

    def apply_operation_effect(self, operation: op.Operation) -> None:
        if isinstance(operation, op.ChangeModelOperation):
            self._state.config.model_name = operation.model_name
            self._state.config.thinking = None
            return
        if isinstance(operation, op.ChangeThinkingOperation):
            self._state.config.thinking = operation.thinking
            return
        if isinstance(operation, op.ChangeCompactModelOperation):
            self._state.config.compact_model = operation.model_name
            return
        if isinstance(operation, op.ChangeSubAgentModelOperation):
            self._state.config.sub_agent_models[operation.sub_agent_type] = operation.model_name

    def config_snapshot(self) -> SessionConfig:
        return SessionConfig(
            model_name=self._state.config.model_name,
            thinking=self._state.config.thinking.model_copy(deep=True)
            if self._state.config.thinking is not None
            else None,
            compact_model=self._state.config.compact_model,
            sub_agent_models=dict(self._state.config.sub_agent_models),
        )

    def snapshot(self) -> SessionActorSnapshot:
        return SessionActorSnapshot(
            session_id=self.session_id,
            active_root_task=self._state.active_root_task,
            child_task_count=len(self._state.child_task_ids),
            pending_request_count=len(self._state.pending_requests),
            is_idle=self.is_idle(),
            config=self.config_snapshot(),
        )

    def has_active_root_task(self) -> bool:
        return self._state.active_root_task is not None

    def is_idle(self) -> bool:
        return (
            self._state.active_root_task is None
            and self._reserved_root is None
            and not self._state.child_task_ids
            and not self._state.pending_requests
            and not self._state.task_handles
            and self._prefetched_control is None
            and self._prefetched_normal is None
            and self.control_mailbox.empty()
            and self.normal_mailbox.empty()
        )

    def idle_for_seconds(self, now: float | None = None) -> float | None:
        if not self.is_idle():
            self._state.idle_since_monotonic = None
            return None

        current = now if now is not None else time.monotonic()
        if self._state.idle_since_monotonic is None:
            self._state.idle_since_monotonic = current
            return 0.0
        return current - self._state.idle_since_monotonic

    def _mark_active(self) -> None:
        self._state.idle_since_monotonic = None

    def _refresh_idle_since(self) -> None:
        if self.is_idle() and self._state.idle_since_monotonic is None:
            self._state.idle_since_monotonic = time.monotonic()

    def _finalize_pending_request(self, request_id: str) -> None:
        pending = self._state.pending_requests.pop(request_id, None)
        if pending is None:
            return
        self._refresh_idle_since()

    async def _run_loop(self) -> None:
        while True:
            item = await self._next_item()
            try:
                if isinstance(item, _StopSignal):
                    return
                generation = self._queued_run_generations.pop(item.id, self._run_generation)
                work_generation = self._queued_work_generations.pop(item.id, self._work_generation)
                cancelled = item.id in self._cancelled_run_ids
                self._cancelled_run_ids.discard(item.id)
                if (
                    generation != self._run_generation
                    or work_generation != self._work_generation
                    or cancelled
                    or (self._task_admission_blocks and _starts_session_work(item))
                    or self._root_admission_reserved(item)
                ):
                    await self._reject_operation(item, None)
                    continue
                active_root_task = self._state.active_root_task
                if _is_root_operation(item) and active_root_task is not None:
                    await self._reject_operation(item, active_root_task.task_id)
                    continue
                if _is_root_operation(item):
                    self._state.active_root_task = RootTaskState(
                        operation_id=item.id,
                        task_id=item.id,
                        kind=_root_task_kind(item),
                    )
                try:
                    await self._handle_operation(item)
                except Exception as exc:
                    # The registry's lifecycle wrapper already emitted the
                    # failure events and cleared the completed-op state. The
                    # loop itself must survive a crashed operation: if it
                    # died, every later operation for this session would sit
                    # in the mailbox with no consumer — a silent, permanent
                    # hang for any attached client.
                    log_debug(
                        f"[{self.session_id}] operation {item.id[:8]} crashed; actor loop continues: {exc}",
                        debug_type=DebugType.EXECUTION,
                    )
                    self.mark_operation_completed(item.id)
            finally:
                if isinstance(item, _StopSignal) or _is_control_operation(item):
                    self.control_mailbox.task_done()
                else:
                    self.normal_mailbox.task_done()

    async def _next_item(self) -> op.Operation | _StopSignal:
        normal_available = self._prefetched_normal is not None or not self.normal_mailbox.empty()
        control_available = self._prefetched_control is not None or not self.control_mailbox.empty()
        if self._state.control_burst_count >= self._control_burst_quota and normal_available:
            self._state.control_burst_count = 0
            return self._take_normal()

        if control_available:
            item = self._take_control()
            if isinstance(item, _StopSignal):
                return item
            self._state.control_burst_count += 1
            return item

        if normal_available:
            self._state.control_burst_count = 0
            return self._take_normal()

        control_task = asyncio.create_task(self.control_mailbox.get())
        normal_task = asyncio.create_task(self.normal_mailbox.get())
        done, pending = await asyncio.wait({control_task, normal_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        for task in pending:
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if control_task in done and normal_task in done:
            control_item = control_task.result()
            normal_item = normal_task.result()
            if isinstance(control_item, _StopSignal) or self._state.control_burst_count < self._control_burst_quota:
                self._prefetched_normal = normal_item
                selected_task = control_task
                selected = control_item
            else:
                self._prefetched_control = control_item
                selected_task = normal_task
                selected = normal_item
        else:
            selected_task = next(iter(done))
            selected = selected_task.result()
        if isinstance(selected, _StopSignal):
            return selected
        if selected_task is control_task:
            self._state.control_burst_count += 1
        else:
            self._state.control_burst_count = 0
        return selected

    def _take_control(self) -> op.Operation | _StopSignal:
        prefetched = self._prefetched_control
        if prefetched is not None:
            self._prefetched_control = None
            return prefetched
        return self.control_mailbox.get_nowait()

    def _take_normal(self) -> op.Operation:
        prefetched = self._prefetched_normal
        if prefetched is not None:
            self._prefetched_normal = None
            return prefetched
        return self.normal_mailbox.get_nowait()


def _is_root_operation(operation: op.Operation) -> bool:
    return isinstance(
        operation,
        op.RunAgentOperation
        | op.RunBashOperation
        | op.ContinueAgentOperation
        | op.CompactSessionOperation
        | op.RequestModelOperation
        | op.RequestSubAgentModelOperation,
    )


def _starts_session_work(operation: op.Operation) -> bool:
    return _is_root_operation(operation) or isinstance(
        operation,
        op.SteerAgentOperation
        | op.QueueFollowUpOperation
        | op.AskSideQuestionOperation
        | op.GenerateAwaySummaryOperation,
    )


def _is_control_operation(operation: op.Operation) -> bool:
    return isinstance(
        operation,
        op.SteerAgentOperation
        | op.QueueFollowUpOperation
        | op.ManageShellOperation
        | op.ManageTasksOperation
        | op.InterruptOperation
        | op.StopSubAgentsOperation
        | op.StopAllTasksOperation
        | op.UserInteractionRespondOperation
        | op.ChangeEffortOperation
        | op.CloseSessionOperation,
    )


def _root_task_kind(operation: op.Operation) -> str:
    if isinstance(operation, op.RunAgentOperation | op.ContinueAgentOperation):
        return "agent"
    if isinstance(operation, op.RunBashOperation):
        return "bash"
    if isinstance(operation, op.CompactSessionOperation):
        return "compact"
    if isinstance(
        operation,
        op.RequestModelOperation | op.RequestSubAgentModelOperation,
    ):
        return "config_request"
    raise RuntimeError(f"unsupported root operation kind: {operation.type.value}")
