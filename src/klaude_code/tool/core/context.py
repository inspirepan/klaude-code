from __future__ import annotations

import asyncio
import builtins
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from klaude_code.tool.shell.task_manager import ShellTaskManager

from klaude_code.protocol import message, user_interaction
from klaude_code.protocol.background_task import TaskRequest, TaskResponse
from klaude_code.protocol.models import FileChangeSummary, FileStatus, SubAgentState, TodoItem
from klaude_code.protocol.peer import PeerInfo, PeerReceipt
from klaude_code.protocol.sub_agent import SubAgentResult
from klaude_code.session.session import Session

type FileTracker = MutableMapping[str, FileStatus]

GetInterruptResultFn = Callable[[], message.ToolResultMessage | None]

RunSubtask = Callable[
    [
        SubAgentState,
        Callable[[str], None] | None,
    ],
    Awaitable[SubAgentResult],
]

RequestUserInteraction = Callable[
    [
        str,
        user_interaction.UserInteractionSource,
        user_interaction.UserInteractionRequestPayload,
        str | None,
    ],
    Awaitable[user_interaction.UserInteractionResponse],
]

EmitToolOutputDelta = Callable[[str], Awaitable[None]]


@dataclass
class TodoContext:
    """Todo access interface exposed to tools.

    Tools can only read the current todo list and replace it with
    a new list; they cannot access the full Session object.
    """

    get_todos: Callable[[], list[TodoItem]]
    set_todos: Callable[[list[TodoItem]], None]


def build_todo_context(session: Session) -> TodoContext:
    """Create a TodoContext backed by the given session."""

    def _set_todos(todos: list[TodoItem]) -> None:
        session.todos = todos

    return TodoContext(get_todos=lambda: session.todos, set_todos=_set_todos)


class HandoffManagerABC(Protocol):
    def send_handoff(self, goal: str) -> str: ...


class TaskControlPort(Protocol):
    async def manage(
        self, session_id: str, work_dir: Path, request: TaskRequest, *, activity: asyncio.Event | None = None
    ) -> TaskResponse: ...


class PeerControlPort(Protocol):
    async def list(self, sender: str, work_dir: Path) -> builtins.list[PeerInfo]: ...

    async def send(self, sender: str, target: str, body: str, reply_to: str | None = None) -> PeerReceipt: ...


@dataclass(frozen=True)
class ToolContext:
    """Tool execution context.

    This object is shallow-immutable: fields cannot be reassigned, but fields
    may reference mutable objects (e.g., FileTracker).
    """

    file_tracker: FileTracker
    todo_context: TodoContext
    session_id: str
    work_dir: Path
    file_change_summary: FileChangeSummary | None = None
    run_subtask: RunSubtask | None = None
    record_sub_agent_session_id: Callable[[str], None] | None = None
    register_tool_interrupt_result_getter: Callable[[GetInterruptResultFn], None] | None = None
    handoff_manager: HandoffManagerABC | None = None
    request_user_interaction: RequestUserInteraction | None = None
    emit_tool_output_delta: EmitToolOutputDelta | None = None
    tool_batch_id: str | None = None
    tool_batch_index: int | None = None
    tool_batch_size: int | None = None
    shell_task_manager: ShellTaskManager | None = None
    task_control: TaskControlPort | None = None
    peer_control: PeerControlPort | None = None
    pending_input_activity: asyncio.Event | None = None
    operation_id: str | None = None
