"""
Operation protocol for the executor system.

This module defines the operation types and submission structure
that the executor uses to handle different types of requests.
"""

from __future__ import annotations

from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from klaude_code.protocol.background_task import TaskRequest
from klaude_code.protocol.llm_param import EffortLevel, Thinking
from klaude_code.protocol.message import UserInputPayload
from klaude_code.protocol.user_interaction import UserInteractionResponse

if TYPE_CHECKING:
    from klaude_code.protocol.op_handler import OperationHandler


class OperationType(Enum):
    """Enumeration of supported operation types."""

    RUN_AGENT = "run_agent"
    STEER_AGENT = "follow_up_agent"  # Historical wire value for steering.
    QUEUE_FOLLOW_UP = "queue_follow_up"
    RUN_BASH = "run_bash"
    MANAGE_SHELL = "manage_shell"
    MANAGE_TASKS = "manage_tasks"
    CONTINUE_AGENT = "continue_agent"
    COMPACT_SESSION = "compact_session"
    CHANGE_MODEL = "change_model"
    CHANGE_COMPACT_MODEL = "change_compact_model"
    CHANGE_SUB_AGENT_MODEL = "change_sub_agent_model"
    CHANGE_THINKING = "change_thinking"
    CHANGE_EFFORT = "change_effort"
    REQUEST_MODEL = "request_model"
    REQUEST_SUB_AGENT_MODEL = "request_sub_agent_model"
    GET_SESSION_STATS = "get_session_stats"
    GET_CONTEXT_USAGE = "get_context_usage"
    CLEAR_SESSION = "clear_session"
    FORK_AND_SWITCH_SESSION = "fork_and_switch_session"
    INTERRUPT = "interrupt"
    STOP_SUB_AGENTS = "stop_sub_agents"
    STOP_ALL_TASKS = "stop_all_tasks"
    CLOSE_SESSION = "close_session"
    USER_INTERACTION_RESPOND = "user_interaction_respond"
    INIT_AGENT = "init_agent"
    GENERATE_AWAY_SUMMARY = "generate_away_summary"
    ASK_SIDE_QUESTION = "ask_side_question"
    REWIND_WITH_SUMMARY = "rewind_with_summary"


class Operation(BaseModel):
    """Base class for all operations that can be submitted to the executor."""

    type: OperationType
    id: str = Field(default_factory=lambda: uuid4().hex)

    async def execute(self, handler: OperationHandler) -> None:
        """Execute this operation using the given handler."""
        raise NotImplementedError("Subclasses must implement execute()")


class RunAgentOperation(Operation):
    """Operation for launching an agent task for a given session."""

    type: OperationType = OperationType.RUN_AGENT
    session_id: str
    input: UserInputPayload
    # Wake a queued batch without re-appending a head withdrawn during launch.
    queued_input: bool = False

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_run_agent(self)


class SteerAgentOperation(Operation):
    """Queue user input for admission at the next safe step boundary."""

    type: OperationType = OperationType.STEER_AGENT
    session_id: str
    input: UserInputPayload

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_steer_agent(self)


class QueueFollowUpOperation(Operation):
    """Queue user input until the running task would naturally finish."""

    type: OperationType = OperationType.QUEUE_FOLLOW_UP
    session_id: str
    input: UserInputPayload

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_queue_follow_up(self)


class RunBashOperation(Operation):
    """Operation for running a user-entered bash-mode command."""

    type: OperationType = OperationType.RUN_BASH
    session_id: str
    command: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_run_bash(self)


class ManageShellOperation(Operation):
    """Inspect or stop background shells, including during an active turn."""

    type: OperationType = OperationType.MANAGE_SHELL
    session_id: str
    action: Literal["list", "output", "stop"]
    task_id: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=16384, ge=1, le=65536)

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_manage_shell(self)


class ManageTasksOperation(Operation):
    """Control owned background tasks without starting a model turn."""

    type: OperationType = OperationType.MANAGE_TASKS
    session_id: str
    request: TaskRequest

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_manage_tasks(self)


class ContinueAgentOperation(Operation):
    """Operation for continuing an agent task without adding a new user message.

    Used for recovery after interruptions (network errors, API failures, etc.).
    """

    type: OperationType = OperationType.CONTINUE_AGENT
    session_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_continue_agent(self)


class CompactSessionOperation(Operation):
    """Operation for compacting a session's conversation history."""

    type: OperationType = OperationType.COMPACT_SESSION
    session_id: str
    reason: Literal["threshold", "overflow", "manual"]
    focus: str | None = None
    will_retry: bool = False

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_compact_session(self)


class ChangeModelOperation(Operation):
    """Operation for changing the model used by the active agent session."""

    type: OperationType = OperationType.CHANGE_MODEL
    session_id: str
    model_name: str
    save_as_default: bool = False
    # When False, do not emit WelcomeEvent (which renders a banner/panel).
    # This is useful for in-prompt model switching where extra output is noisy.
    emit_welcome_event: bool = True

    # When False, do not emit the "Switched to: …" developer message.
    # This is useful for in-prompt model switching where extra output is noisy.
    emit_switch_message: bool = True

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_change_model(self)


class ChangeCompactModelOperation(Operation):
    """Operation for changing the compact model (used for session compaction)."""

    type: OperationType = OperationType.CHANGE_COMPACT_MODEL
    session_id: str
    model_name: str | None
    save_as_default: bool = False

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_change_compact_model(self)


class ChangeThinkingOperation(Operation):
    """Operation for changing the thinking/reasoning configuration."""

    type: OperationType = OperationType.CHANGE_THINKING
    session_id: str
    thinking: Thinking
    emit_welcome_event: bool = True
    emit_switch_message: bool = True

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_change_thinking(self)


class ChangeEffortOperation(Operation):
    """Operation for changing the reasoning effort level for the active session."""

    type: OperationType = OperationType.CHANGE_EFFORT
    session_id: str
    effort: EffortLevel
    emit_welcome_event: bool = False
    emit_switch_message: bool = False

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_change_effort(self)


class ChangeSubAgentModelOperation(Operation):
    """Operation for changing the model used by a specific sub-agent.

    The change is always persisted to the config: it has no session-level
    semantics.
    """

    type: OperationType = OperationType.CHANGE_SUB_AGENT_MODEL
    session_id: str
    sub_agent_type: str
    # When None, clear explicit override and fall back to the sub-agent's default
    # behavior.
    model_name: str | None

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_change_sub_agent_model(self)


class RequestModelOperation(Operation):
    """Operation for interactively selecting and changing the main model."""

    type: OperationType = OperationType.REQUEST_MODEL
    session_id: str
    initial_search_text: str | None = None
    save_as_default: bool = True
    emit_welcome_event: bool = True
    emit_switch_message: bool = True

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_request_model(self)


class RequestSubAgentModelOperation(Operation):
    """Operation for interactively selecting sub-agent/compact/fast model configuration."""

    type: OperationType = OperationType.REQUEST_SUB_AGENT_MODEL
    session_id: str
    save_as_default: bool = True

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_request_sub_agent_model(self)


class GetSessionStatsOperation(Operation):
    """Operation for querying current session stats summary."""

    type: OperationType = OperationType.GET_SESSION_STATS
    session_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_get_session_stats(self)


class GetContextUsageOperation(Operation):
    """Operation for querying estimated context-window usage by category."""

    type: OperationType = OperationType.GET_CONTEXT_USAGE
    session_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_get_context_usage(self)


class ClearSessionOperation(Operation):
    """Operation for clearing the active session and starting a new one."""

    type: OperationType = OperationType.CLEAR_SESSION
    session_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_clear_session(self)


class ForkAndSwitchSessionOperation(Operation):
    """Operation for switching to an already-forked session."""

    type: OperationType = OperationType.FORK_AND_SWITCH_SESSION
    session_id: str
    new_session_id: str
    original_session_short_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_fork_and_switch_session(self)


class RewindWithSummaryOperation(Operation):
    """User-facing `/rewind`: summarize the tail ``[pivot..end]`` into a
    ForkSummaryEntry appended to a newly forked session, then emit
    ForkSummaryReadyEvent so frontends can switch.

    ``pivot_index`` indexes the pivot UserMessage in the session's
    conversation_history (validated by the Runtime); -1 rewinds the entire
    conversation. See ``agent/rewind/AGENTS.md``.
    """

    type: OperationType = OperationType.REWIND_WITH_SUMMARY
    session_id: str
    pivot_index: int
    # Exact text of the pivot UserMessage as the picker saw it. The picker
    # indexes its own loaded (rebuilt) history view, which diverges from the
    # Runtime's live list for compacted sessions — the Runtime resolves the
    # pivot in the equivalent rebuilt space and rejects on text mismatch.
    pivot_text: str | None = None

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_rewind_with_summary(self)


class InterruptOperation(Operation):
    """Operation for interrupting currently running tasks."""

    type: OperationType = OperationType.INTERRUPT
    session_id: str
    # Optional turn identity captured by interactive frontends when the user
    # requests the interrupt. If that turn has already ended, the interrupt is
    # stale and must not cancel a newer turn in the same session.
    expected_operation_id: str | None = None
    # Withdraw the interrupted user message from history when the turn
    # produced no visible output. Only frontends that restore the text into
    # their input box (TUI Esc) should set this — otherwise the message would
    # silently vanish.
    retract_unanswered_input: bool = False
    # Keep draining queued steering messages after the interrupt settles. TUI Esc
    # sets this (an Esc mid-queue moves on to the next queued message);
    # headless `interrupt` leaves it False — the session must stay stopped.
    resume_follow_ups: bool = False  # Historical wire field name for steering.

    async def execute(self, handler: OperationHandler) -> None:
        """Execute interrupt by cancelling active tasks."""
        await handler.handle_interrupt(self)


class StopSubAgentsOperation(Operation):
    """Stop owned child runs without closing their durable sessions."""

    type: OperationType = OperationType.STOP_SUB_AGENTS
    session_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_stop_sub_agents(self)


class StopAllTasksOperation(Operation):
    """Stop session work and owned descendants without closing durable sessions."""

    type: OperationType = OperationType.STOP_ALL_TASKS
    session_id: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_stop_all_tasks(self)


class CloseSessionOperation(Operation):
    """Operation for closing a session runtime explicitly."""

    type: OperationType = OperationType.CLOSE_SESSION
    session_id: str
    force: bool = False

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_close_session(self)


class UserInteractionRespondOperation(Operation):
    """Operation for sending user interaction response back to core."""

    type: OperationType = OperationType.USER_INTERACTION_RESPOND
    session_id: str
    request_id: str
    response: UserInteractionResponse

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_user_interaction_respond(self)


class InitAgentOperation(Operation):
    """Operation for initializing an agent and replaying history if any.

    The caller must always provide session_id and work_dir.
    If the target session does not exist yet, a new session will be initialized.
    """

    type: OperationType = OperationType.INIT_AGENT
    session_id: str
    work_dir: Path
    defer_welcome_context: bool = False
    defer_replay: bool = False
    # Rehydrating a reclaimed actor during a local session switch: no welcome banner should
    # appear in the middle of the transcript.
    suppress_welcome: bool = False

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_init_agent(self)


class GenerateAwaySummaryOperation(Operation):
    """Operation for generating a "while you were away" recap.

    Triggered either by the /recap slash command (source="manual") or by the
    prompt-idle coordinator after a task finishes and the prompt stays idle
    for a while (source="auto"). The handler runs a small-fast model query
    over recent history and emits an AwaySummaryEvent.
    """

    type: OperationType = OperationType.GENERATE_AWAY_SUMMARY
    session_id: str
    source: Literal["auto", "manual"] = "auto"

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_generate_away_summary(self)


class AskSideQuestionOperation(Operation):
    """Operation for answering a `/btw` side question next to the running task.

    The handler forks the session's LLM history for a single-turn answer and
    never appends the answer to the conversation the model sees, so a side
    question can be asked mid-task without disturbing it. ``id`` doubles as
    the request id the UI correlates its pending indicator with.
    """

    type: OperationType = OperationType.ASK_SIDE_QUESTION
    session_id: str
    question: str

    async def execute(self, handler: OperationHandler) -> None:
        await handler.handle_ask_side_question(self)


def _iter_operation_classes(base: type[Operation]) -> list[type[Operation]]:
    classes: list[type[Operation]] = []
    for subclass in base.__subclasses__():
        classes.append(subclass)
        classes.extend(_iter_operation_classes(subclass))
    return classes


def _operation_type_map() -> dict[str, type[Operation]]:
    mapping: dict[str, type[Operation]] = {}
    for operation_cls in _iter_operation_classes(Operation):
        default_type = operation_cls.model_fields["type"].default
        if isinstance(default_type, OperationType):
            mapping[default_type.value] = operation_cls
    return mapping


_OPERATION_TYPE_TO_CLASS = _operation_type_map()


def parse_operation(payload: dict[str, object]) -> Operation:
    """Parse a serialized operation (wire format) into its concrete class."""
    raw_type = payload.get("type")
    if isinstance(raw_type, OperationType):
        raw_type = raw_type.value
    if not isinstance(raw_type, str):
        raise ValueError("invalid operation payload: missing type")
    operation_cls = _OPERATION_TYPE_TO_CLASS.get(raw_type)
    if operation_cls is None:
        raise ValueError(f"unknown operation type: {raw_type}")
    return operation_cls.model_validate(payload)
