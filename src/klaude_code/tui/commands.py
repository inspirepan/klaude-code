from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from rich.console import RenderableType

from klaude_code.protocol import events
from klaude_code.protocol.shell_task import ShellTaskSnapshot


@dataclass(frozen=True, slots=True)
class DynamicSeparatorText:
    factory: Callable[[], str | None]

    def render(self) -> str | None:
        return self.factory()


SeparatorText = str | DynamicSeparatorText
PromptStatusLineKind = Literal["status", "metadata"]
PromptStatusFragments = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class PromptStatusLine:
    text: str
    kind: PromptStatusLineKind = "status"
    fragments: PromptStatusFragments = ()
    show_spinner: bool = True
    inline_spinner: bool = False
    waiting: bool = False
    refresh_elapsed: bool = False


@dataclass(frozen=True, slots=True)
class RenderCommand:
    pass


@dataclass(frozen=True, slots=True)
class MainTaskStatus(RenderCommand):
    """Background-task footer under the status rows; None hides it."""

    text: str | None


@dataclass(frozen=True, slots=True)
class RenderWelcome(RenderCommand):
    event: events.WelcomeEvent


@dataclass(frozen=True, slots=True)
class RenderWelcomeContext(RenderCommand):
    event: events.WelcomeContextEvent


@dataclass(frozen=True, slots=True)
class RenderUserMessage(RenderCommand):
    event: events.UserMessageEvent


@dataclass(frozen=True, slots=True)
class RenderTimeMarker(RenderCommand):
    label: str


@dataclass(frozen=True, slots=True)
class RenderTurnTiming(RenderCommand):
    """One-line wall-clock timing of a finished main-agent turn (compact/brief view).

    Rendered directly above the task metadata block; the expanded view gets its
    coarse clock from ``RenderTimeMarker`` instead.
    """

    label: str
    duration_s: float


@dataclass(frozen=True, slots=True)
class RenderTaskStart(RenderCommand):
    event: events.TaskStartEvent


@dataclass(frozen=True, slots=True)
class RenderDeveloperMessage(RenderCommand):
    event: events.DeveloperMessageEvent


@dataclass(frozen=True, slots=True)
class RenderNotice(RenderCommand):
    event: events.NoticeEvent


@dataclass(frozen=True, slots=True)
class RenderAwaySummary(RenderCommand):
    event: events.AwaySummaryEvent


@dataclass(frozen=True, slots=True)
class RenderSideQuestion(RenderCommand):
    event: events.SideQuestionEvent


@dataclass(frozen=True, slots=True)
class RenderSessionStats(RenderCommand):
    event: events.SessionStatsEvent


@dataclass(frozen=True, slots=True)
class RenderContextUsage(RenderCommand):
    event: events.ContextUsageEvent


@dataclass(frozen=True, slots=True)
class RenderBashCommandStart(RenderCommand):
    event: events.BashCommandStartEvent


@dataclass(frozen=True, slots=True)
class AppendBashCommandOutput(RenderCommand):
    event: events.BashCommandOutputDeltaEvent


@dataclass(frozen=True, slots=True)
class RenderBashCommandEnd(RenderCommand):
    event: events.BashCommandEndEvent


@dataclass(frozen=True, slots=True)
class RenderToolCall(RenderCommand):
    event: events.ToolCallEvent
    shell_task: ShellTaskSnapshot | None = None


@dataclass(frozen=True, slots=True)
class RenderToolResult(RenderCommand):
    event: events.ToolResultEvent
    is_sub_agent_session: bool


@dataclass(frozen=True, slots=True)
class RenderToolBlock(RenderCommand):
    """Atomic paired tool call + result rendered together in expanded mode."""

    call_event: events.ToolCallEvent
    result_event: events.ToolResultEvent
    is_sub_agent_session: bool
    shell_task: ShellTaskSnapshot | None = None


@dataclass(frozen=True, slots=True)
class RenderCompactToolResult(RenderCommand):
    event: events.ToolResultEvent
    arguments: str


@dataclass(frozen=True, slots=True)
class RenderTaskMetadata(RenderCommand):
    event: events.TaskMetadataEvent


@dataclass(frozen=True, slots=True)
class RenderTaskFileChangeSummary(RenderCommand):
    event: events.TaskFileChangeSummaryEvent


@dataclass(frozen=True, slots=True)
class RenderTaskFinish(RenderCommand):
    event: events.TaskFinishEvent
    interrupted: bool = False


@dataclass(frozen=True, slots=True)
class SubAgentSummary:
    session_id: str
    title: str
    description: str
    status: Literal["success", "error", "aborted"]
    model_id: str | None
    duration_s: float | None
    tool_count: int
    token_count: int | None
    result_summary: str
    effort: str | None = None
    model_label: str | None = None


@dataclass(frozen=True, slots=True)
class RenderSubAgentBatchSummary(RenderCommand):
    summaries: tuple[SubAgentSummary, ...]


@dataclass(frozen=True, slots=True)
class RenderInterrupt(RenderCommand):
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class RenderError(RenderCommand):
    event: events.ErrorEvent


@dataclass(frozen=True, slots=True)
class StartThinkingStream(RenderCommand):
    session_id: str


@dataclass(frozen=True, slots=True)
class AppendThinking(RenderCommand):
    session_id: str
    content: str


@dataclass(frozen=True, slots=True)
class EndThinkingStream(RenderCommand):
    session_id: str


@dataclass(frozen=True, slots=True)
class RenderSubAgentThinking(RenderCommand):
    session_id: str
    content: str


@dataclass(frozen=True, slots=True)
class RenderSubAgentResponse(RenderCommand):
    session_id: str
    content: str


@dataclass(frozen=True, slots=True)
class StartAssistantStream(RenderCommand):
    session_id: str


@dataclass(frozen=True, slots=True)
class AppendAssistant(RenderCommand):
    session_id: str
    content: str


@dataclass(frozen=True, slots=True)
class EndAssistantStream(RenderCommand):
    session_id: str


@dataclass(frozen=True, slots=True)
class BackgroundTasksStatus(RenderCommand):
    event: events.BackgroundTasksUpdatedEvent


@dataclass(frozen=True, slots=True)
class RenderTaskControlResult(RenderCommand):
    event: events.TaskControlResultEvent


@dataclass(frozen=True, slots=True)
class SpinnerStart(RenderCommand):
    pass


@dataclass(frozen=True, slots=True)
class SpinnerStop(RenderCommand):
    pass


@dataclass(frozen=True, slots=True)
class SpinnerStatusLine:
    text: RenderableType
    session_id: str | None = None
    sub_agent_continuation: bool = False
    sub_agent_animated: bool = True
    # False on the wrapped remainder of a continuation, which aligns under the
    # leading marker rather than repeating it.
    continuation_leading: bool = True
    # Single-cell tool icon (e.g. "→", "$", "±") for sub-agent tool rows;
    # defaults to None which renders the "↳ " continuation marker.
    continuation_mark: str | None = None
    waiting: bool = False


@dataclass(frozen=True, slots=True)
class SpinnerUpdate(RenderCommand):
    right_text: RenderableType | None
    status_lines: tuple[SpinnerStatusLine, ...] = ()
    separator_text: SeparatorText | None = None


@dataclass(frozen=True, slots=True)
class PrintBlankLine(RenderCommand):
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class TaskClockStart(RenderCommand):
    pass


@dataclass(frozen=True, slots=True)
class TaskClockClear(RenderCommand):
    pass


@dataclass(frozen=True, slots=True)
class RenderCompactionSummary(RenderCommand):
    summary: str
    kept_items_brief: tuple[tuple[str, int, str], ...] = ()  # (item_type, count, preview)
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class RenderForkSummary(RenderCommand):
    """`/rewind` summary panel (ForkSummaryEntry replay/live)."""

    summary: str
    source_message_count: int
    tokens_before: int | None = None
    cache_hit_rate: float | None = None


@dataclass(frozen=True, slots=True)
class RenderForkCacheHitRate(RenderCommand):
    fork_label: str
    cache_read_tokens: int
    cache_creation_tokens: int
    input_tokens: int
    cache_hit_rate: float
    fallback_used: bool


@dataclass(frozen=True, slots=True)
class RenderHandoff(RenderCommand):
    summary: str
    session_id: str | None = None


@dataclass(frozen=True, slots=True)
class RenderRewind(RenderCommand):
    # Legacy: only emitted when replaying an old session's RewindEntry.
    checkpoint_id: int
    note: str
    rationale: str
    original_user_message: str
    messages_discarded: int | None = None


@dataclass(frozen=True, slots=True)
class UpdateTerminalTitlePrefix(RenderCommand):
    prefix: str | None
    model_name: str | None
    session_title: str | None = None


@dataclass(frozen=True, slots=True)
class StartTitleBlink(RenderCommand):
    model_name: str | None
    session_title: str | None = None


@dataclass(frozen=True, slots=True)
class StopTitleBlink(RenderCommand):
    pass
