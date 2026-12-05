from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Protocol

from pydantic import BaseModel

from klaude_code.llm import LLMClientABC
from klaude_code.protocol import events as protocol_events
from klaude_code.protocol import llm_param, message, op
from klaude_code.session.session import Session

from .types import CommandName

if TYPE_CHECKING:
    from klaude_code.tui.terminal.selector import ItemStyleTransform, SelectItem


class AgentProfile(Protocol):
    """Protocol for the agent's active model profile."""

    @property
    def llm_client(self) -> LLMClientABC: ...

    @property
    def system_prompt(self) -> str | None: ...

    @property
    def tools(self) -> list[llm_param.ToolSchema]: ...


class Agent(Protocol):
    """Protocol for Agent objects passed to commands."""

    session: Session

    @property
    def profile(self) -> AgentProfile | None: ...


class InlineSelector(Protocol):
    async def __call__[T](
        self,
        message: str,
        items: list[SelectItem[T]],
        *,
        initial_value: T | None = None,
        pointer: str = "→",
        use_search_filter: bool = True,
        highlight_pointed_item: bool = True,
        item_style_transform: ItemStyleTransform | None = None,
    ) -> T | None: ...


class CommandResult(BaseModel):
    """Result of a command execution."""

    events: (
        list[
            protocol_events.NoticeEvent
            | protocol_events.ErrorEvent
            | protocol_events.WelcomeEvent
            | protocol_events.ReplayHistoryEvent
            | protocol_events.SessionStatsEvent
            | protocol_events.ContextUsageEvent
            | protocol_events.ModelChangedEvent
            | protocol_events.ThinkingChangedEvent
            | protocol_events.SubAgentModelChangedEvent
            | protocol_events.CompactModelChangedEvent
            | protocol_events.RefreshDisplayEvent
        ]
        | None
    ) = None  # List of UI events to display immediately
    operations: list[op.Operation] | None = None
    open_task_panel: bool = False
    toast: str | None = None


class CommandABC(ABC):
    """Abstract base class for slash commands."""

    @property
    @abstractmethod
    def name(self) -> CommandName | str:
        """Command name without the leading slash."""
        pass

    @property
    @abstractmethod
    def summary(self) -> str:
        """Brief description of what this command does."""
        pass

    @property
    def is_interactive(self) -> bool:
        """Whether this command is interactive."""
        return False

    @property
    def supports_inline_selection(self) -> bool:
        return False

    @property
    def runs_in_background(self) -> bool:
        """Whether this command is dispatched immediately, even mid-task.

        Busy-time Enter normally queues the input as a steering message. A background
        command skips the queue: it is dispatched as soon as it is typed and the
        TUI never waits for it, so its operations must be safe to run next to an
        active task.
        """
        return False

    @property
    def support_addition_params(self) -> bool:
        """Whether this command support additional parameters."""
        return False

    @property
    def placeholder(self) -> str:
        """Placeholder text for additional parameters in help display."""
        return "instructions"

    @abstractmethod
    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        """
        Execute the command.

        Args:
            agent: The agent instance
            user_input: User input with text containing command arguments (without command name)

        Returns:
            CommandResult: Result of the command execution
        """
        pass
