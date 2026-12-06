"""Operation dispatcher: wiring layer that routes operations to handlers."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from klaude_code.agent.agent_profile import DefaultModelProfileProvider, ModelProfileProvider
from klaude_code.agent.runtime.agent_ops import ActiveTask, AgentOperationHandler
from klaude_code.agent.runtime.config_ops import ConfigHandler, ModelSwitcher
from klaude_code.agent.runtime.llm import LLMClients
from klaude_code.agent.runtime.sub_agent import SubAgentLauncher
from klaude_code.agent.runtime.task_manager import TaskManager
from klaude_code.control.event_bus import EventBus
from klaude_code.control.runtime.actor import SessionActor
from klaude_code.control.runtime.registry import SessionRegistry
from klaude_code.protocol import events, op, user_interaction
from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference
from klaude_code.protocol.message import UserInputPayload
from klaude_code.protocol.op_handler import OperationHandler
from klaude_code.protocol.peer import PeerInfo, PeerReceipt
from klaude_code.protocol.user_interaction import PendingUserInteractionRequest
from klaude_code.tool.shell.task_manager import ShellTaskManager

type PeerInfoList = list[PeerInfo]
type ListPeers = Callable[[str, Path], Awaitable[PeerInfoList]]
type MessagePeer = Callable[[str, str, str, str | None], Awaitable[PeerReceipt]]


class PeerControl:
    """Narrow callback bridge; discovery and scheduling stay process-owned."""

    def __init__(self) -> None:
        self.list_callback: ListPeers | None = None
        self.send_callback: MessagePeer | None = None

    async def list(self, sender: str, work_dir: Path) -> PeerInfoList:
        if self.list_callback is None:
            raise ValueError("Peer discovery is unavailable")
        return await self.list_callback(sender, work_dir)

    async def send(self, sender: str, target: str, body: str, reply_to: str | None = None) -> PeerReceipt:
        if self.send_callback is None:
            raise ValueError("Peer messaging is unavailable")
        return await self.send_callback(sender, target, body, reply_to)


@dataclass(frozen=True)
class OperationDispatcherPorts:
    close_session: Callable[[str, bool], Awaitable[bool]]
    # Sub-agent sessions run through their own actors; the launcher submits
    # and awaits operations on them via these facade entry points.
    submit_operation: Callable[[op.Operation], Awaitable[str]]
    wait_for_operation: Callable[[str], Awaitable[Literal["completed", "rejected", "failed"] | None]]


class OperationDispatcher:
    """
    Context object providing shared state and operation handlers.

    This context is passed to operations when they execute, allowing them
    to access shared resources like the event bus and active sessions.

    Implements the OperationHandler protocol via structural subtyping.
    """

    def __init__(
        self,
        event_bus: EventBus,
        llm_clients: LLMClients,
        session_registry: SessionRegistry,
        ports: OperationDispatcherPorts,
        model_profile_provider: ModelProfileProvider | None = None,
        shell_task_manager: ShellTaskManager | None = None,
    ):
        self._event_bus = event_bus
        self.llm_clients: LLMClients = llm_clients
        self._session_registry = session_registry
        self._ports = ports
        self.peer_control = PeerControl()
        self._shell_task_manager = shell_task_manager
        self._task_control_tasks: dict[str, asyncio.Task[None]] = {}
        self.task_manager = TaskManager(
            shell_task_manager,
            self._stop_child_run,
            self.emit_event,
            pin_owner=lambda owner, task_id, active: session_registry.ensure_session_actor(owner).set_lifecycle_pin(
                task_id, active
            ),
            hold_child_admission=lambda session_id, operation_id: session_registry.ensure_session_actor(
                session_id
            ).reserve_root_admission(operation_id),
            send_agent=self._send_to_child_agent,
        )

        resolved_profile_provider = model_profile_provider or DefaultModelProfileProvider()
        self.model_profile_provider: ModelProfileProvider = resolved_profile_provider

        self._agent_operation_handler = AgentOperationHandler(
            emit_event=self.emit_event,
            llm_clients=llm_clients,
            model_profile_provider=resolved_profile_provider,
            session_registry=session_registry,
            request_user_interaction=self.request_user_interaction,
            shell_task_manager=shell_task_manager,
            task_manager=self.task_manager,
            peer_control=self.peer_control,
        )
        self._sub_agent_launcher = SubAgentLauncher(
            handler=self._agent_operation_handler,
            event_bus=event_bus,
            submit_operation=ports.submit_operation,
            wait_for_operation=ports.wait_for_operation,
            task_manager=self.task_manager,
        )
        self._agent_operation_handler.set_sub_agent_launcher(self._sub_agent_launcher)
        self._model_switcher = ModelSwitcher(resolved_profile_provider)
        self._config_handler = ConfigHandler(
            agent_operation_handler=self._agent_operation_handler,
            model_switcher=self._model_switcher,
            emit_event=self.emit_event,
            request_user_interaction=self._request_operation_user_interaction,
            current_session_id=self.current_session_id,
        )

    async def _request_operation_user_interaction(
        self,
        session_id: str,
        request_id: str,
        source: user_interaction.UserInteractionSource,
        payload: user_interaction.UserInteractionRequestPayload,
    ) -> user_interaction.UserInteractionResponse:
        return await self.request_user_interaction(
            PendingUserInteractionRequest(
                request_id=request_id,
                session_id=session_id,
                source=source,
                tool_call_id=None,
                payload=payload,
            )
        )

    async def request_user_interaction(
        self,
        request: PendingUserInteractionRequest,
    ) -> user_interaction.UserInteractionResponse:
        await self.emit_event(
            events.UserInteractionRequestEvent(
                session_id=request.session_id,
                request_id=request.request_id,
                source=request.source,
                tool_call_id=request.tool_call_id,
                payload=request.payload,
            )
        )
        return await self._session_registry.request_user_interaction(request)

    def cancel_pending_user_interactions(self, *, session_id: str | None) -> list[PendingUserInteractionRequest]:
        return self._session_registry.cancel_pending_interactions_with_requests(session_id=session_id)

    async def _emit_interaction_cancelled_events(
        self,
        requests: list[PendingUserInteractionRequest],
        *,
        reason: Literal["user_cancelled", "interrupt", "shutdown", "session_close"],
    ) -> None:
        for request in requests:
            await self.emit_event(
                events.UserInteractionCancelledEvent(
                    session_id=request.session_id,
                    request_id=request.request_id,
                    reason=reason,
                ),
                causation_id=request.request_id,
            )
            await self.emit_event(
                events.UserInteractionResolvedEvent(
                    session_id=request.session_id,
                    request_id=request.request_id,
                    status="cancelled",
                ),
                causation_id=request.request_id,
            )

    async def emit_event(
        self,
        event: events.Event,
        *,
        operation_id: str | None = None,
        task_id: str | None = None,
        causation_id: str | None = None,
    ) -> None:
        """Publish an event to the runtime event bus."""
        await self._event_bus.publish(
            event,
            operation_id=operation_id,
            task_id=task_id,
            causation_id=causation_id,
        )

    def current_session_id(self) -> str | None:
        """Return the primary active session id, if any.

        This is a convenience wrapper used by the CLI, which conceptually
        operates on a single interactive session per process.
        """

        return self._agent_operation_handler.current_session_id()

    def get_session_llm_clients(self, session_id: str) -> LLMClients:
        """Return the client set owned by an initialized session."""
        return self._agent_operation_handler.get_session_llm_clients(session_id)

    async def _send_to_child_agent(
        self,
        task: BackgroundTaskSnapshot,
        owner_work_dir: Path,
        text: str,
    ) -> tuple[BackgroundTaskSnapshot, str]:
        """Steer a running child sub-agent or spawn a managed follow-up task on its existing session."""
        child_session_id = task.ref.session_id
        if not child_session_id:
            raise ValueError(f"Agent task {task.ref.task_id} has no bound session yet.")
        if task.status == "stopping":
            raise ValueError(f"Agent task {task.ref.task_id} is stopping and cannot accept messages.")

        payload = UserInputPayload(text=text)
        if task.status in {"queued", "running"}:
            actor = self._session_registry.get_session_actor(child_session_id)
            agent = actor.get_agent() if actor is not None else None
            if agent is None:
                raise ValueError(f"Agent task {task.ref.task_id} is still initializing; retry once running.")
            # Queues steering on the active/starting child turn without racing the reserved root admission slot.
            agent.steer(payload)
            return task, f"Steered running agent task {task.ref.task_id}."

        # Terminal child task: launch a NEW managed task reusing the child session so wait/output/delivery work cleanly.
        new_task = await self._sub_agent_launcher.continue_sub_agent(
            owner_session_id=task.ref.owner_session_id,
            owner_work_dir=owner_work_dir,
            child_session_id=child_session_id,
            prompt=text,
            description=task.description,
            agent_type=task.agent_type,
        )
        return (
            new_task,
            f"Started follow-up agent task {new_task.ref.task_id} (reusing session {child_session_id}). "
            f"Use ManageTasks(action='wait', task_id='{new_task.ref.task_id}') to wait for its result.",
        )

    async def handle_init_agent(self, operation: op.InitAgentOperation) -> None:
        """Initialize an agent for a session and replay history to UI."""
        await self._agent_operation_handler.init_agent(
            operation.session_id,
            work_dir=operation.work_dir,
            defer_welcome_context=operation.defer_welcome_context,
            defer_replay=operation.defer_replay,
            suppress_welcome=operation.suppress_welcome,
        )

    async def handle_run_agent(self, operation: op.RunAgentOperation) -> None:
        await self._agent_operation_handler.run_agent(operation)

    async def handle_steer_agent(self, operation: op.SteerAgentOperation) -> None:
        await self._agent_operation_handler.steer_agent(operation)

    async def handle_queue_follow_up(self, operation: op.QueueFollowUpOperation) -> None:
        await self._agent_operation_handler.queue_follow_up(operation)

    async def handle_run_bash(self, operation: op.RunBashOperation) -> None:
        await self._agent_operation_handler.run_bash(operation)

    async def handle_manage_shell(self, operation: op.ManageShellOperation) -> None:
        manager = self._shell_task_manager
        if manager is None:
            return
        actor = self._session_registry.get_session_actor(operation.session_id)
        agent = actor.get_agent() if actor is not None else None
        work_dir = agent.session.work_dir if agent is not None else None
        try:
            tasks = await manager.list_tasks(operation.session_id, work_dir=work_dir)
            if operation.action == "list":
                await self.emit_event(events.ShellTasksUpdatedEvent(session_id=operation.session_id, tasks=tasks))
                content = (
                    "\n".join(
                        f"{task.task_id}  {task.status}  exit={task.exit_code}  {task.description or task.command}"
                        for task in tasks
                    )
                    or "No background shell tasks."
                )
            else:
                task_id = operation.task_id
                if task_id is None:
                    if not tasks:
                        raise ValueError("No background shell tasks.")
                    task_id = tasks[-1].task_id
                if operation.action == "stop":
                    task = await manager.stop_task(operation.session_id, task_id)
                    content = f"{task.task_id}: {task.status}; log: {task.output_path}"
                else:
                    offset = operation.offset
                    if operation.task_id is None and offset == 0:
                        task = next(task for task in tasks if task.task_id == task_id)
                        with contextlib.suppress(OSError):
                            offset = max(0, Path(task.output_path).stat().st_size - operation.limit)
                    output = await manager.read_output(
                        operation.session_id, task_id, offset=offset, limit=operation.limit
                    )
                    content = (
                        f"{output.task.task_id}: {output.task.status}; log: {output.task.output_path}\n"
                        f"{output.output}\nNext offset: {output.next_offset}"
                    )
        except (ValueError, KeyError, OSError) as exc:
            await self.emit_event(events.NoticeEvent(session_id=operation.session_id, content=str(exc), is_error=True))
            return
        await self.emit_event(events.NoticeEvent(session_id=operation.session_id, content=content))

    async def handle_manage_tasks(self, operation: op.ManageTasksOperation) -> None:
        if operation.request.action == "wait":
            task = asyncio.create_task(self._manage_tasks(operation))
            self._task_control_tasks[operation.id] = task
            task.add_done_callback(lambda _task: self._task_control_tasks.pop(operation.id, None))
            return
        await self._manage_tasks(operation)

    async def _manage_tasks(self, operation: op.ManageTasksOperation) -> None:
        actor = self._session_registry.get_session_actor(operation.session_id)
        agent = actor.get_agent() if actor is not None else None
        try:
            if agent is None:
                raise ValueError("Session is unavailable.")
            response = await self.task_manager.manage(
                operation.session_id,
                agent.session.work_dir,
                operation.request,
                activity=agent.pending_input_activity,
            )
        except Exception as exc:
            await self.emit_event(
                events.TaskControlResultEvent(
                    session_id=operation.session_id, request=operation.request, error=str(exc)
                )
            )
            return
        await self.emit_event(
            events.TaskControlResultEvent(session_id=operation.session_id, request=operation.request, response=response)
        )

    async def handle_continue_agent(self, operation: op.ContinueAgentOperation) -> None:
        await self._agent_operation_handler.continue_agent(operation)

    async def handle_compact_session(self, operation: op.CompactSessionOperation) -> None:
        await self._agent_operation_handler.compact_session(operation)

    async def handle_generate_away_summary(self, operation: op.GenerateAwaySummaryOperation) -> None:
        await self._agent_operation_handler.generate_away_summary(operation)

    async def handle_ask_side_question(self, operation: op.AskSideQuestionOperation) -> None:
        await self._agent_operation_handler.ask_side_question(operation)

    def cancel_side_questions(self, session_id: str) -> None:
        self._agent_operation_handler.cancel_side_questions(session_id)

    def has_running_side_questions(self) -> bool:
        return self._agent_operation_handler.has_running_side_questions()

    async def stop_auxiliary_tasks(self, session_id: str | None = None) -> None:
        await self._agent_operation_handler.stop_auxiliary_tasks(session_id)

    async def handle_change_model(self, operation: op.ChangeModelOperation) -> None:
        await self._config_handler.handle_change_model(operation)

    async def handle_change_thinking(self, operation: op.ChangeThinkingOperation) -> None:
        await self._config_handler.handle_change_thinking(operation)

    async def handle_change_effort(self, operation: op.ChangeEffortOperation) -> None:
        await self._config_handler.handle_change_effort(operation)

    async def handle_change_sub_agent_model(self, operation: op.ChangeSubAgentModelOperation) -> None:
        await self._config_handler.handle_change_sub_agent_model(operation)

    async def handle_change_compact_model(self, operation: op.ChangeCompactModelOperation) -> None:
        await self._config_handler.handle_change_compact_model(operation)

    async def handle_request_model(self, operation: op.RequestModelOperation) -> None:
        await self._config_handler.handle_request_model(operation)

    async def handle_request_sub_agent_model(self, operation: op.RequestSubAgentModelOperation) -> None:
        await self._config_handler.handle_request_sub_agent_model(operation)

    async def handle_get_session_stats(self, operation: op.GetSessionStatsOperation) -> None:
        await self._config_handler.handle_get_session_stats(operation)

    async def handle_get_context_usage(self, operation: op.GetContextUsageOperation) -> None:
        await self._config_handler.handle_get_context_usage(operation)

    async def handle_clear_session(self, operation: op.ClearSessionOperation) -> None:
        await self._agent_operation_handler.clear_session(operation.session_id)

    async def handle_fork_and_switch_session(self, operation: op.ForkAndSwitchSessionOperation) -> None:
        await self._agent_operation_handler.fork_and_switch_session(
            session_id=operation.session_id,
            new_session_id=operation.new_session_id,
            original_session_short_id=operation.original_session_short_id,
        )

    async def handle_rewind_with_summary(self, operation: op.RewindWithSummaryOperation) -> None:
        await self._agent_operation_handler.rewind_with_summary(operation)

    async def handle_interrupt(self, operation: op.InterruptOperation) -> None:
        """Handle an interrupt by invoking agent.on_interrupt() and cancelling tasks."""
        if operation.expected_operation_id is not None:
            actor = self._session_registry.get_session_actor(operation.session_id)
            root = actor.snapshot().active_root_task if actor is not None else None
            if root is None or root.operation_id != operation.expected_operation_id:
                return
        # Cancel before the root unwinds and removes its interaction futures,
        # so clients receive cancellation/resolution events for these requests.
        cancelled_requests = self.cancel_pending_user_interactions(session_id=operation.session_id)
        await self._agent_operation_handler.interrupt(
            operation.session_id,
            expected_operation_id=operation.expected_operation_id,
            retract_unanswered_input=operation.retract_unanswered_input,
            resume_steering=operation.resume_follow_ups,
        )
        await self._emit_interaction_cancelled_events(cancelled_requests, reason="interrupt")

    async def _stop_child_run(self, ref: TaskReference) -> None:
        if ref.session_id is None or ref.operation_id is None:
            return
        # Wait until this specific submitted run is admitted or has terminated.
        # A stop must never target a later explicit resume of the same session.
        actor = self._session_registry.get_session_actor(ref.session_id)
        if actor is None:
            await self.task_manager.stop_shell_tasks(ref.session_id, operation_id=ref.operation_id)
            return
        agent = actor.get_agent()
        if agent is None or agent.session.parent_session_id != ref.owner_session_id:
            raise ValueError("Child is not owned by this session")
        # Also cancel admission that has not registered on the registry yet.
        actor.cancel_queued_run(ref.operation_id)
        while True:
            root = actor.snapshot().active_root_task
            if root is not None:
                if root.operation_id == ref.operation_id:
                    with actor.block_task_admission():
                        await self.handle_interrupt(
                            op.InterruptOperation(
                                session_id=ref.session_id,
                                expected_operation_id=ref.operation_id,
                            )
                        )
                        await self.task_manager.stop_shell_tasks(ref.session_id, operation_id=ref.operation_id)
                    return
                break
            # The collector remains authoritative about operation completion.
            if self._session_registry.get_session_actor_for_operation(ref.operation_id) is None:
                break
            await asyncio.sleep(0.001)
        await self.task_manager.stop_shell_tasks(ref.session_id, operation_id=ref.operation_id)

    async def handle_stop_sub_agents(self, operation: op.StopSubAgentsOperation) -> None:
        actor = self._session_registry.get_session_actor(operation.session_id)
        agent = actor.get_agent() if actor is not None else None
        if agent is None:
            raise ValueError("Session is unavailable; child agents were not stopped.")
        await self.task_manager.stop_sub_agents(operation.session_id, agent.session.work_dir)
        for child in self._session_registry.list_session_actors():
            child_agent = child.get_agent()
            if child_agent is None or child_agent.session.parent_session_id != operation.session_id:
                continue
            child.cancel_queued_runs()
            if not child.snapshot().is_idle:
                await self.handle_interrupt(op.InterruptOperation(session_id=child.session_id))
            if child_agent.steering_count() or child_agent.follow_up_count():
                await child_agent.clear_queued_inputs(self.emit_event)

    async def handle_stop_all_tasks(self, operation: op.StopAllTasksOperation) -> None:
        actor = self._session_registry.get_session_actor(operation.session_id)
        if actor is None or actor.get_agent() is None:
            raise ValueError("Session is unavailable; tasks were not stopped.")
        failures: list[Exception] = []

        async def attempt(action: Awaitable[object]) -> None:
            try:
                await action
            except Exception as exc:
                failures.append(exc)

        # Keep every discovered owner's admission closed until all cleanup ends.
        # Stop parents before inspecting children so no producer can extend the tree.
        with contextlib.ExitStack() as stack:
            owners: dict[str, SessionActor] = {}

            def discover(owner: SessionActor) -> None:
                if owner.session_id in owners:
                    return
                owners[owner.session_id] = owner
                stack.enter_context(owner.block_task_admission())
                for child in self._session_registry.list_session_actors():
                    child_agent = child.get_agent()
                    if child_agent is not None and child_agent.session.parent_session_id == owner.session_id:
                        discover(child)

            discover(actor)
            visited: set[str] = set()
            while pending := [owner for session_id, owner in owners.items() if session_id not in visited]:
                for owner in pending:
                    session_id = owner.session_id
                    visited.add(session_id)
                    handles = owner.list_active_tasks()
                    await attempt(self.handle_interrupt(op.InterruptOperation(session_id=session_id)))
                    await attempt(self._agent_operation_handler.stop_side_questions(session_id))
                    if any(not handle.task.done() for handle in handles):
                        failures.append(RuntimeError(f"Session {session_id}: tasks did not stop after interrupt"))
                    agent = owner.get_agent()
                    if agent is not None:
                        await attempt(agent.clear_queued_inputs(self.emit_event))
                        await attempt(self.task_manager.stop_all_tasks(session_id, agent.session.work_dir))
                    # Accepted launches can finish creating actors while the root unwinds.
                    for child in self._session_registry.list_session_actors():
                        child_agent = child.get_agent()
                        if child_agent is not None and child_agent.session.parent_session_id == session_id:
                            discover(child)

        if failures:
            raise RuntimeError("Stopping session tasks failed: " + "; ".join(str(exc) for exc in failures))

    async def handle_close_session(self, operation: op.CloseSessionOperation) -> None:
        await self._ports.close_session(operation.session_id, operation.force)

    async def handle_user_interaction_respond(self, operation: op.UserInteractionRespondOperation) -> None:
        try:
            self._session_registry.respond_user_interaction(
                request_id=operation.request_id,
                session_id=operation.session_id,
                response=operation.response,
            )
        except user_interaction.StaleUserInteractionError:
            # Concurrent attached clients can answer the same request. The first
            # answer wins; a late answer must not publish an error or resolution.
            return
        await self.emit_event(
            events.UserInteractionResponseReceivedEvent(
                session_id=operation.session_id,
                request_id=operation.request_id,
                status=operation.response.status,
            ),
            causation_id=operation.request_id,
        )
        if operation.response.status == "cancelled":
            await self.emit_event(
                events.UserInteractionCancelledEvent(
                    session_id=operation.session_id,
                    request_id=operation.request_id,
                    reason="user_cancelled",
                ),
                causation_id=operation.request_id,
            )
        await self.emit_event(
            events.UserInteractionResolvedEvent(
                session_id=operation.session_id,
                request_id=operation.request_id,
                status=operation.response.status,
            ),
            causation_id=operation.request_id,
        )

    def get_active_task(self, operation_id: str) -> ActiveTask | None:
        """Return the active runtime task for an operation id if present."""

        return self._agent_operation_handler.get_active_task(operation_id)

    def list_active_tasks(self) -> list[ActiveTask]:
        return self._agent_operation_handler.list_active_tasks()

    def clear_active_tasks(self) -> None:
        for task in self._task_control_tasks.values():
            task.cancel()
        self._agent_operation_handler.clear_active_tasks()


# Static type check: OperationDispatcher must satisfy OperationHandler protocol.
# If this line causes a type error, OperationDispatcher is missing required methods.
_: type[OperationHandler] = OperationDispatcher
