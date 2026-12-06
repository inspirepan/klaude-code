from __future__ import annotations

import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Any, ClassVar, Literal, override

from rich.cells import cell_len, set_cell_size
from rich.console import Console, ConsoleOptions, RenderResult
from rich.text import Text

from klaude_code.const import (
    SIGINT_DOUBLE_PRESS_EXIT_TEXT,
    STATUS_COMPACTING_TEXT,
    STATUS_COMPOSING_TEXT,
    STATUS_DEFAULT_TEXT,
    STATUS_HANDOFF_TEXT,
    STATUS_HINT_TEXT,
    STATUS_RECAPPING_TEXT,
    STATUS_RUNNING_TEXT,
    STATUS_SHOW_BUFFER_LENGTH,
    STATUS_SIDE_QUESTION_TEXT,
    STATUS_THINKING_TEXT,
)
from klaude_code.protocol import events, tools
from klaude_code.protocol.background_task import ACTIVE_TASK_STATUSES, BackgroundTaskSnapshot
from klaude_code.protocol.model_id import is_gemini_model_any, is_grok_model
from klaude_code.protocol.models import (
    SessionIdUIExtra,
    ShellTaskUIExtra,
    SubAgentState,
    TaskMetadata,
    TaskMetadataItem,
    Usage,
)
from klaude_code.protocol.models.session_status import SessionStatus
from klaude_code.protocol.shell_task import ShellTaskSnapshot
from klaude_code.tui.commands import (
    AppendAssistant,
    AppendBashCommandOutput,
    AppendThinking,
    BackgroundTasksStatus,
    DynamicSeparatorText,
    EndAssistantStream,
    EndThinkingStream,
    MainTaskStatus,
    PrintBlankLine,
    RenderAwaySummary,
    RenderBashCommandEnd,
    RenderBashCommandStart,
    RenderCommand,
    RenderCompactionSummary,
    RenderCompactToolResult,
    RenderContextUsage,
    RenderDeveloperMessage,
    RenderError,
    RenderForkCacheHitRate,
    RenderForkSummary,
    RenderHandoff,
    RenderInterrupt,
    RenderNotice,
    RenderRewind,
    RenderSessionStats,
    RenderSideQuestion,
    RenderSubAgentBatchSummary,
    RenderSubAgentResponse,
    RenderSubAgentThinking,
    RenderTaskControlResult,
    RenderTaskFinish,
    RenderTaskMetadata,
    RenderTaskStart,
    RenderTimeMarker,
    RenderToolBlock,
    RenderToolCall,
    RenderToolResult,
    RenderTurnTiming,
    RenderUserMessage,
    RenderWelcome,
    RenderWelcomeContext,
    SeparatorText,
    SpinnerStart,
    SpinnerStatusLine,
    SpinnerStop,
    SpinnerUpdate,
    StartAssistantStream,
    StartThinkingStream,
    StartTitleBlink,
    StopTitleBlink,
    SubAgentSummary,
    TaskClockClear,
    TaskClockStart,
    UpdateTerminalTitlePrefix,
)
from klaude_code.tui.components import sub_agent as c_sub_agent
from klaude_code.tui.components import tools as c_tools
from klaude_code.tui.components.common import (
    format_compact_count,
    format_compact_token_values,
    format_elapsed_compact,
    format_model_with_effort,
    format_more_lines_indicator,
    format_number,
    format_pascal_case,
)
from klaude_code.tui.components.rich import status as r_status
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.components.tools import (
    extract_shell_task_ui_extra,
    get_agent_active_form,
    get_tool_active_form,
    is_sub_agent_tool,
    parse_tool_arguments,
)
from klaude_code.tui.layout import STATUS_TASK_FOOTER_MARK
from klaude_code.tui.status_runtime import current_elapsed_text
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail, is_visible

# Tools that complete quickly and don't benefit from streaming activity display.
# For models without fine-grained tool JSON streaming (e.g., Gemini), showing these
# in the activity state causes a flash-and-disappear effect.
FAST_TOOLS: frozenset[str] = frozenset(
    {
        tools.READ,
        tools.EDIT,
        tools.WRITE,
        tools.BASH,
        tools.TODO_WRITE,
        tools.APPLY_PATCH,
    }
)

# Expanded-transcript time markers: the first visible block of each 5-minute
# bucket is prefixed with a clock label so the full transcript keeps a coarse
# sense of wall-clock time without timestamping every message.
TIME_MARKER_INTERVAL_S = 300.0


# Tools whose call line must appear immediately in expanded mode instead of
# waiting for their paired result (interactive prompts, async launches, peer
# messages whose body lives in the call, and call-less todo updates).
_IMMEDIATE_EXPANDED_TOOLS: frozenset[str] = frozenset(
    {
        tools.AGENT,
        tools.ASK_USER_QUESTION,
        tools.TODO_WRITE,
        tools.MESSAGE_PEER,
    }
)

# Commands that mark the start of a visible transcript block. Stream chunks
# (Append*/End*) and status-only commands are excluded so a marker never
# interrupts an open Markdown stream or the prompt-owned status UI.
_TIME_MARKER_TRIGGER_COMMANDS: tuple[type[RenderCommand], ...] = (
    RenderUserMessage,
    RenderTaskStart,
    RenderDeveloperMessage,
    RenderNotice,
    RenderAwaySummary,
    RenderSideQuestion,
    RenderBashCommandStart,
    RenderToolCall,
    RenderToolBlock,
    StartThinkingStream,
    RenderSubAgentThinking,
    RenderSubAgentResponse,
    StartAssistantStream,
    RenderInterrupt,
    RenderError,
    RenderCompactionSummary,
    RenderHandoff,
    RenderRewind,
)


def _format_time_marker_label(ts: float) -> str:
    """Format a marker label as 24-hour ``HH:MM``, adding the date when it is not today."""
    dt = datetime.fromtimestamp(ts)
    if dt.date() == datetime.now().date():
        return dt.strftime("%H:%M")
    return dt.strftime("%m-%d %H:%M")


def _format_char_count(char_count: int) -> str:
    return format_compact_count(char_count)


STATUS_LEFT_MIN_WIDTH_CELLS = 10
SUB_AGENT_STATUS_MAX_LINES = 5
SUB_AGENT_TOOL_ACTIVITY_MAX_LINES = 4
SUB_AGENT_STATUS_MAX_HEIGHT_RATIO = 0.8
BASH_STREAM_DELAY_SEC = 3.0

# prompt-toolkit prefixes each status row with its own 4-cell spinner frame,
# outside the Rich render that would otherwise apply the ellipsis.
SIDE_QUESTION_STATUS_RESERVED_CELLS = 4

# `shutil.get_terminal_size()` is an ioctl; the sub-agent status layout calls
# it on every spinner update. Cache it briefly — a stale value for up to a
# second only affects how many rows are shown right after a resize.
_TERMINAL_LINES_CACHE_TTL_S = 1.0
_terminal_lines_cache: tuple[float, int] | None = None
_terminal_columns_cache: tuple[float, int] | None = None


def _terminal_lines() -> int:
    global _terminal_lines_cache
    now = time.monotonic()
    cached = _terminal_lines_cache
    if cached is not None and now - cached[0] < _TERMINAL_LINES_CACHE_TTL_S:
        return cached[1]
    lines = shutil.get_terminal_size((120, 24)).lines
    _terminal_lines_cache = (now, lines)
    return lines


def _terminal_columns() -> int:
    global _terminal_columns_cache
    now = time.monotonic()
    cached = _terminal_columns_cache
    if cached is not None and now - cached[0] < _TERMINAL_LINES_CACHE_TTL_S:
        return cached[1]
    columns = shutil.get_terminal_size((120, 24)).columns
    _terminal_columns_cache = (now, columns)
    return columns


def _empty_bash_chunks() -> list[str]:
    return []


is_cancelled_task_result = events.is_cancelled_task_result


@dataclass
class _PendingBashToolOutput:
    started_at: float
    arguments: str = ""
    chunks: list[str] = field(default_factory=_empty_bash_chunks)
    streaming_started: bool = False


def _normalize_status_text(text: str | None) -> str:
    if text is None:
        return ""
    return text.replace("\n", " ").strip()


def _empty_status_tool_counts() -> dict[str, int]:
    return {}


def _empty_status_tool_ids() -> dict[str, str]:
    return {}


class SpinnerPhase(Enum):
    WAITING = auto()
    THINKING = auto()
    COMPOSING = auto()
    COMPACTING = auto()
    RECAPPING = auto()
    RUNNING = auto()
    CUSTOM = auto()


class ActivityState:
    """Tracks tool activity for spinner display."""

    def __init__(self) -> None:
        self._tool_calls: dict[str, int] = {}
        self._tool_calls_by_id: dict[str, str] = {}
        self._tool_call_texts: dict[str, Text] = {}
        self._sub_agent_tool_calls: dict[str, int] = {}
        self._sub_agent_tool_calls_by_id: dict[str, str] = {}

    def add_tool_call(
        self,
        tool_name: str | Text,
        tool_call_id: str | None = None,
    ) -> None:
        if tool_call_id is not None:
            self._set_tool_call_label(tool_call_id, tool_name)
            return
        label = tool_name.plain if isinstance(tool_name, Text) else tool_name
        self._tool_calls[label] = self._tool_calls.get(label, 0) + 1
        if isinstance(tool_name, Text):
            self._tool_call_texts[label] = tool_name.copy()

    def _set_tool_call_label(self, tool_call_id: str, tool_name: str | Text) -> None:
        existing_tool_name = self._tool_calls_by_id.get(tool_call_id)
        if existing_tool_name is not None:
            self._decrement_tool_call(existing_tool_name)
        label = tool_name.plain if isinstance(tool_name, Text) else tool_name
        self._tool_calls_by_id[tool_call_id] = label
        self._tool_calls[label] = self._tool_calls.get(label, 0) + 1
        if isinstance(tool_name, Text):
            self._tool_call_texts[label] = tool_name.copy()

    def finish_tool_call(self, tool_call_id: str) -> None:
        tool_name = self._tool_calls_by_id.pop(tool_call_id, None)
        if tool_name is not None:
            self._decrement_tool_call(tool_name)

    def _decrement_tool_call(self, tool_name: str) -> None:
        current = self._tool_calls.get(tool_name, 0)
        if current <= 1:
            self._tool_calls.pop(tool_name, None)
            self._tool_call_texts.pop(tool_name, None)
        else:
            self._tool_calls[tool_name] = current - 1

    def add_sub_agent_tool_call(self, tool_call_id: str, tool_name: str) -> None:
        if tool_call_id in self._sub_agent_tool_calls_by_id:
            old_tool_name = self._sub_agent_tool_calls_by_id[tool_call_id]
            self._sub_agent_tool_calls[old_tool_name] = self._sub_agent_tool_calls.get(old_tool_name, 0) - 1
            if self._sub_agent_tool_calls[old_tool_name] <= 0:
                self._sub_agent_tool_calls.pop(old_tool_name, None)
        self._sub_agent_tool_calls_by_id[tool_call_id] = tool_name
        self._sub_agent_tool_calls[tool_name] = self._sub_agent_tool_calls.get(tool_name, 0) + 1

    def finish_sub_agent_tool_call(self, tool_call_id: str, tool_name: str | None = None) -> None:
        existing_tool_name = self._sub_agent_tool_calls_by_id.pop(tool_call_id, None)
        decremented_name = existing_tool_name or tool_name
        if decremented_name is None:
            return

        current = self._sub_agent_tool_calls.get(decremented_name, 0)
        if current <= 1:
            self._sub_agent_tool_calls.pop(decremented_name, None)
        else:
            self._sub_agent_tool_calls[decremented_name] = current - 1

    def clear_tool_calls(self) -> None:
        self._tool_calls = {}
        self._tool_calls_by_id = {}
        self._tool_call_texts = {}

    def clear_for_new_step(self) -> None:
        self._tool_calls = {}
        self._tool_calls_by_id = {}
        self._tool_call_texts = {}

    def reset(self) -> None:
        self._tool_calls = {}
        self._tool_calls_by_id = {}
        self._tool_call_texts = {}
        self._sub_agent_tool_calls = {}
        self._sub_agent_tool_calls_by_id = {}

    def blocked_on_sub_agents(self) -> bool:
        return bool(self._sub_agent_tool_calls) and not self._tool_calls

    def get_activity_text(self) -> Text | None:
        if self._tool_calls or self._sub_agent_tool_calls:
            activity_text = Text()

            def _append_counts(counts: dict[str, int], styled_labels: dict[str, Text] | None = None) -> None:
                first = True
                for name, count in counts.items():
                    if not first:
                        activity_text.append(", ", style=ThemeKey.STATUS_TEXT)
                    label = styled_labels.get(name) if styled_labels is not None else None
                    activity_text.append(label.copy() if label is not None else Text(name, style=ThemeKey.STATUS_TEXT))
                    if count > 1:
                        activity_text.append(f" x {count}", style=ThemeKey.STATUS_TEXT)
                    first = False

            if self._sub_agent_tool_calls:
                _append_counts(self._sub_agent_tool_calls)
                if self._tool_calls:
                    activity_text.append(", ", style=ThemeKey.STATUS_TEXT)

            if self._tool_calls:
                detailed_calls = {
                    name: count for name, count in self._tool_calls.items() if name in self._tool_call_texts
                }
                pending_calls = {
                    name: count for name, count in self._tool_calls.items() if name not in self._tool_call_texts
                }
                if detailed_calls:
                    _append_counts(detailed_calls, self._tool_call_texts)
                    pending_count = sum(pending_calls.values())
                    if pending_count:
                        activity_text.append(f" · {pending_count} pending", style=ThemeKey.STATUS_HINT)
                else:
                    _append_counts(pending_calls)

            return activity_text
        return None


class SpinnerStatusState:
    """State machine for spinner status plus task/session metadata."""

    def __init__(self) -> None:
        self._phase = SpinnerPhase.WAITING
        self._custom_status: str | None = None
        self._toast_status: str | None = None
        self._composing_buffer_length: int = 0
        self._thinking_buffer_length: int = 0
        self._activity = ActivityState()
        self._token_input: int | None = None
        self._token_cached: int | None = None
        self._token_cache_write: int | None = None
        self._token_output: int | None = None
        self._token_thought: int | None = None
        self._cache_hit_rate: float | None = None
        self._context_size: int | None = None
        self._context_effective_limit: int | None = None
        self._context_percent: float | None = None
        self._compaction_count: int = 0
        self._cost_totals: dict[str, float] = {}
        self._sub_agent_costs: dict[str, dict[str, float]] = {}

    def reset(self) -> None:
        self._enter_phase(SpinnerPhase.WAITING)
        self._toast_status = None
        self._activity.reset()
        self._token_input = None
        self._token_cached = None
        self._token_cache_write = None
        self._token_output = None
        self._token_thought = None
        self._cache_hit_rate = None
        self._context_size = None
        self._context_effective_limit = None
        self._context_percent = None
        self._compaction_count = 0
        self._cost_totals.clear()
        self._sub_agent_costs.clear()

    def clear_task_state(self) -> None:
        """Clear task-scoped spinner state while keeping session metadata."""

        self._enter_phase(SpinnerPhase.WAITING)
        self._toast_status = None
        self._activity.reset()

    def _enter_phase(self, phase: SpinnerPhase, *, custom_status: str | None = None) -> None:
        self._phase = phase
        self._custom_status = custom_status if phase is SpinnerPhase.CUSTOM else None
        self._composing_buffer_length = 0
        self._thinking_buffer_length = 0

    def enter_waiting(self) -> None:
        self._enter_phase(SpinnerPhase.WAITING)

    def enter_thinking(self) -> None:
        self._enter_phase(SpinnerPhase.THINKING)

    def enter_compacting(self) -> None:
        self._enter_phase(SpinnerPhase.COMPACTING)

    def enter_recapping(self) -> None:
        self._enter_phase(SpinnerPhase.RECAPPING)

    def enter_running(self) -> None:
        self._enter_phase(SpinnerPhase.RUNNING)

    def set_toast_status(self, status: str | None) -> None:
        self._toast_status = status

    def set_reasoning_status(self, status: str | None) -> None:
        if status is None:
            self.enter_waiting()
            return
        if status == STATUS_THINKING_TEXT:
            self.enter_thinking()
            return
        if status == STATUS_COMPACTING_TEXT:
            self.enter_compacting()
            return
        if status == STATUS_RUNNING_TEXT:
            self.enter_running()
            return
        self._enter_phase(SpinnerPhase.CUSTOM, custom_status=status)

    def clear_default_reasoning_status(self) -> None:
        """Clear the phase only when the spinner is in the default thinking state."""
        if self._phase is SpinnerPhase.THINKING:
            self.enter_waiting()

    def set_composing(self, composing: bool) -> None:
        if composing:
            self._enter_phase(SpinnerPhase.COMPOSING)
            return
        if self._phase is SpinnerPhase.COMPOSING:
            self.enter_waiting()

    def set_buffer_length(self, length: int) -> None:
        if self._phase is SpinnerPhase.COMPOSING:
            self._composing_buffer_length = length

    def set_thinking_buffer_length(self, length: int) -> None:
        if self._phase is SpinnerPhase.THINKING:
            self._thinking_buffer_length = length

    def add_tool_call(
        self,
        tool_name: str | Text,
        tool_call_id: str | None = None,
    ) -> None:
        self._activity.add_tool_call(tool_name, tool_call_id)

    def finish_tool_call(self, tool_call_id: str) -> None:
        self._activity.finish_tool_call(tool_call_id)

    def clear_tool_calls(self) -> None:
        self._activity.clear_tool_calls()

    def add_sub_agent_tool_call(self, tool_call_id: str, tool_name: str) -> None:
        self._activity.add_sub_agent_tool_call(tool_call_id, tool_name)

    def finish_sub_agent_tool_call(self, tool_call_id: str, tool_name: str | None = None) -> None:
        self._activity.finish_sub_agent_tool_call(tool_call_id, tool_name)

    def blocked_on_sub_agents(self) -> bool:
        """Whether the only running tool calls are blocking Agent calls."""
        return self._activity.blocked_on_sub_agents()

    def is_waiting_for_tasks(self, active_tool_ids: set[str], waiting_tool_ids: set[str]) -> bool:
        return self._phase is SpinnerPhase.WAITING and bool(active_tool_ids) and active_tool_ids <= waiting_tool_ids

    def clear_for_new_step(self) -> None:
        self._activity.clear_for_new_step()
        if self._phase is SpinnerPhase.COMPOSING:
            self.enter_waiting()

    def set_context_usage(self, usage: Usage) -> None:
        has_token_usage = any(
            (
                usage.input_tokens,
                usage.cached_tokens,
                usage.cache_write_tokens,
                usage.output_tokens,
                usage.reasoning_tokens,
            )
        )
        if has_token_usage:
            self._token_input = (self._token_input or 0) + usage.net_input_tokens
            self._token_cached = (self._token_cached or 0) + usage.cached_tokens
            self._token_cache_write = (self._token_cache_write or 0) + usage.cache_write_tokens
            self._token_output = (self._token_output or 0) + usage.net_output_tokens
            self._token_thought = (self._token_thought or 0) + usage.reasoning_tokens

        context_percent = usage.context_usage_percent
        if context_percent is not None:
            self._context_size = usage.context_size
            self._context_effective_limit = usage.effective_context_limit
            self._context_percent = context_percent

        total_cost = usage.total_cost
        if total_cost is not None:
            self._cost_totals[usage.currency] = self._cost_totals.get(usage.currency, 0.0) + total_cost

    def set_sub_agent_costs(self, metadata: TaskMetadataItem) -> bool:
        key = (
            f"background:{metadata.background_task_id}"
            if metadata.background_task_id is not None
            else f"turn:{metadata.created_at.isoformat()}"
        )
        totals: dict[str, float] = {}
        for task in metadata.sub_agent_task_metadata:
            usage = task.usage
            if usage is not None and usage.total_cost is not None and usage.total_cost > 0:
                totals[usage.currency] = totals.get(usage.currency, 0.0) + usage.total_cost
        previous = self._sub_agent_costs.get(key, {})
        if previous == totals:
            return False
        for currency in previous.keys() | totals.keys():
            self._cost_totals[currency] = (
                self._cost_totals.get(currency, 0.0) + totals.get(currency, 0.0) - previous.get(currency, 0.0)
            )
        self._sub_agent_costs[key] = totals
        return True

    def notify_compaction(self) -> None:
        self._compaction_count += 1

    def set_cache_hit_rate(self, cache_hit_rate: float) -> None:
        self._cache_hit_rate = cache_hit_rate

    def get_activity_text(self) -> Text | None:
        """Expose current activity for tests and UI composition."""
        return self._activity.get_activity_text()

    def _base_status_text(self) -> Text | None:
        match self._phase:
            case SpinnerPhase.WAITING:
                return None
            case SpinnerPhase.THINKING:
                text = Text(STATUS_THINKING_TEXT, style=ThemeKey.STATUS_TEXT)
                if STATUS_SHOW_BUFFER_LENGTH and self._thinking_buffer_length > 0:
                    text.append(
                        f" ({_format_char_count(self._thinking_buffer_length)} chars)", style=ThemeKey.STATUS_TEXT
                    )
                return text
            case SpinnerPhase.COMPOSING:
                text = Text(STATUS_COMPOSING_TEXT, style=ThemeKey.STATUS_TEXT)
                if STATUS_SHOW_BUFFER_LENGTH and self._composing_buffer_length > 0:
                    text.append(
                        f" ({_format_char_count(self._composing_buffer_length)} chars)", style=ThemeKey.STATUS_TEXT
                    )
                return text
            case SpinnerPhase.COMPACTING:
                return Text(STATUS_COMPACTING_TEXT, style=ThemeKey.STATUS_TEXT)
            case SpinnerPhase.RECAPPING:
                return Text(STATUS_RECAPPING_TEXT, style=ThemeKey.STATUS_TEXT)
            case SpinnerPhase.RUNNING:
                return Text(STATUS_RUNNING_TEXT, style=ThemeKey.STATUS_TEXT)
            case SpinnerPhase.CUSTOM:
                return Text(self._custom_status or "", style=ThemeKey.STATUS_TEXT)

    def get_status(self) -> Text:
        if self._toast_status:
            return Text(self._toast_status, style=ThemeKey.STATUS_TOAST)

        base_status = self._base_status_text()
        activity_text = self._activity.get_activity_text()

        if self._phase is SpinnerPhase.COMPOSING and activity_text is not None:
            status_text = activity_text
            status_text.append("…", style=ThemeKey.STATUS_TEXT)
        elif base_status is not None:
            status_text = base_status
            if activity_text:
                status_text.append(" | ")
                status_text.append_text(activity_text)
        elif activity_text:
            status_text = activity_text
            status_text.append("…", style=ThemeKey.STATUS_TEXT)
        else:
            status_text = Text(STATUS_DEFAULT_TEXT, style=ThemeKey.STATUS_TEXT)

        status_cells = cell_len(status_text.plain)
        min_status_cells = STATUS_LEFT_MIN_WIDTH_CELLS
        if status_cells < min_status_cells:
            status_text.append(" " * (min_status_cells - status_cells), style=ThemeKey.STATUS_TEXT)
        return status_text

    def _build_metadata_text(self, *, narrow: bool, include_elapsed: bool) -> Text | None:
        parts: list[str] = []
        if self._token_input is not None and self._token_output is not None:
            if narrow:
                token_parts = list(
                    format_compact_token_values(
                        input_tokens=self._token_input,
                        cached_tokens=self._token_cached or 0,
                        cache_write_tokens=self._token_cache_write or 0,
                        output_tokens=self._token_output,
                        reasoning_tokens=self._token_thought or 0,
                    ).values()
                )
            else:
                token_parts = [f"in {format_number(self._token_input)}"]
            if not narrow and self._token_cached and self._token_cached > 0:
                cache_text = f"cache {format_number(self._token_cached)}"
                if self._cache_hit_rate is not None:
                    cache_text += f" ({self._cache_hit_rate:.0%})"
                token_parts.append(cache_text)
            if not narrow and self._token_cache_write and self._token_cache_write > 0:
                token_parts.append(f"cache+ {format_number(self._token_cache_write)}")
            if not narrow:
                token_parts.append(f"out {format_number(self._token_output)}")
            if not narrow and self._token_thought and self._token_thought > 0:
                token_parts.append(f"thought {format_number(self._token_thought)}")
            parts.append(" ".join(token_parts) if narrow else " · ".join(token_parts))

        if (
            self._context_size is not None
            and self._context_effective_limit is not None
            and self._context_percent is not None
        ):
            if parts:
                parts.append(" · ")
            parts.append(
                f"{format_number(self._context_size)}/{format_number(self._context_effective_limit)} "
                f"({self._context_percent:.1f}%)"
            )
            if self._compaction_count > 0:
                parts.append(f" · compact {self._compaction_count}")

        costs = self._cost_totals
        if costs:
            if parts:
                parts.append(" · ")
            if not narrow:
                parts.append("cost ")
            parts.append(
                " ".join(f"{'¥' if currency == 'CNY' else '$'}{value:.4f}" for currency, value in costs.items())
            )

        if include_elapsed:
            current_elapsed = current_elapsed_text()
            if current_elapsed is not None:
                if parts:
                    parts.append(" · ")
                parts.append(current_elapsed)

        if not parts:
            return None
        return Text("".join(parts), style=ThemeKey.METADATA_DIM)

    def get_right_text(self) -> r_status.ResponsiveDynamicText | None:
        metadata_text = self._build_metadata_text(narrow=False, include_elapsed=False)
        if metadata_text is None:
            return None

        def _render(*, narrow: bool) -> Text:
            built = self._build_metadata_text(narrow=narrow, include_elapsed=False)
            return built if built is not None else Text("")

        return _StatusMetadataText(
            lambda: _render(narrow=False),
            lambda: _render(narrow=True),
        )

    def get_separator_text(self) -> SeparatorText:
        return DynamicSeparatorText(self._build_separator_text)

    def _build_separator_text(self) -> str:
        elapsed = current_elapsed_text()
        if elapsed is None:
            return STATUS_HINT_TEXT
        return f"{elapsed} · {STATUS_HINT_TEXT}"


class _StatusMetadataText(r_status.ResponsiveDynamicText):
    @override
    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        # The stopped spinner renders metadata directly for the prompt footer.
        # Use the same narrow form as the running status stack.
        yield r_status.StackedStatusText(metadata_text=self)


@dataclass(frozen=True, slots=True)
class _CompactToolActivityLine:
    text: Text
    mark: str | None = None


@dataclass
class _SubAgentToolActivity:
    tool_name: str
    arguments: str = ""
    status: str | None = None

    def render(self, message_target_label: Callable[[str], str] | None = None) -> Text:
        display_name = f"{get_tool_active_form(self.tool_name)}…" if self.status is None else None
        return c_tools.render_compact_tool_activity(
            self.tool_name,
            self.arguments,
            display_name=display_name,
            status=self.status,
            max_target_chars=None,
            message_target_label=message_target_label,
        )


@dataclass
class _SessionState:
    session_id: str
    sub_agent_state: SubAgentState | None = None
    parent_session_id: str | None = None
    model_id: str | None = None
    model_label: str | None = None
    effort: str | None = None
    has_execution_model: bool = False
    assistant_stream_active: bool = False
    thinking_stream_active: bool = False
    assistant_char_count: int = 0
    sub_agent_assistant_content: list[str] = field(default_factory=list)
    sub_agent_assistant_end: events.AssistantTextEndEvent | None = None
    thinking_char_count: int = 0
    thinking_content: list[str] = field(default_factory=list)
    thinking_started_at: float | None = None
    task_started_at: float | None = None
    task_finished_at: float | None = None
    step_count: int = 0
    task_active: bool = False
    compacting: bool = False
    status_composing: bool = False
    status_tool_calls: dict[str, int] = field(default_factory=_empty_status_tool_counts)
    status_tool_calls_by_id: dict[str, str] = field(default_factory=_empty_status_tool_ids)
    tool_activities: dict[str, _SubAgentToolActivity] = field(default_factory=dict)
    tool_call_ids: set[str] = field(default_factory=set)
    shell_tasks: dict[str, ShellTaskSnapshot] = field(default_factory=dict)
    background_tasks: dict[str, BackgroundTaskSnapshot] | None = None
    background_status: str | None = None
    pending_interactions: dict[str, str] = field(default_factory=dict)
    waiting_task_tools: set[str] = field(default_factory=set)
    active_tool_call_ids: set[str] = field(default_factory=set)
    rendered_background_metadata: set[str] = field(default_factory=set)
    task_metadata: TaskMetadata | None = None
    task_result: str = ""
    result_summary: str = ""
    terminal_status: Literal["success", "error", "aborted"] | None = None
    compact_batch_flushed: bool = False

    @property
    def is_sub_agent(self) -> bool:
        return self.sub_agent_state is not None

    def should_skip_tool_activity(self, tool_name: str) -> bool:
        """Check if tool activity should be skipped for non-streaming models."""
        if self.model_id is None:
            return False
        if tool_name not in FAST_TOOLS:
            return False
        return is_gemini_model_any(self.model_id) or is_grok_model(self.model_id)

    def clear_status_activity(self) -> None:
        self.active_tool_call_ids.clear()
        self.status_composing = False
        self.status_tool_calls = {}
        self.status_tool_calls_by_id = {}
        self.tool_activities = {}

    def start_status_step(self) -> None:
        self.status_composing = False
        self.status_tool_calls = {}
        self.status_tool_calls_by_id = {}

    def start_thinking(self, timestamp: float) -> None:
        self.thinking_stream_active = True
        self.thinking_char_count = 0
        self.thinking_content = []
        self.thinking_started_at = timestamp

    def append_thinking(self, content: str, *, retain_content: bool = False) -> None:
        self.thinking_char_count += len(content)
        if retain_content:
            self.thinking_content.append(content)

    def reset_thinking(self) -> None:
        self.thinking_stream_active = False
        self.thinking_char_count = 0
        self.thinking_content = []
        self.thinking_started_at = None

    def finish_thinking(self) -> str:
        content = "".join(self.thinking_content)
        self.reset_thinking()
        return content

    def add_status_tool_call(self, tool_call_id: str, tool_name: str) -> None:
        if tool_call_id in self.status_tool_calls_by_id:
            old_tool_name = self.status_tool_calls_by_id[tool_call_id]
            old_count = self.status_tool_calls.get(old_tool_name, 0) - 1
            if old_count <= 0:
                self.status_tool_calls.pop(old_tool_name, None)
            else:
                self.status_tool_calls[old_tool_name] = old_count
        self.status_tool_calls_by_id[tool_call_id] = tool_name
        self.status_tool_calls[tool_name] = self.status_tool_calls.get(tool_name, 0) + 1

    def finish_status_tool_call(self, tool_call_id: str) -> None:
        tool_name = self.status_tool_calls_by_id.pop(tool_call_id, None)
        if tool_name is None:
            return
        current = self.status_tool_calls.get(tool_name, 0)
        if current <= 1:
            self.status_tool_calls.pop(tool_name, None)
        else:
            self.status_tool_calls[tool_name] = current - 1

    def status_title(self) -> str:
        if self.sub_agent_state is None:
            return "Tasking"
        return format_pascal_case(self.sub_agent_state.sub_agent_type)

    def status_description(self) -> str:
        if self.sub_agent_state is None:
            return ""
        return _normalize_status_text(self.sub_agent_state.sub_agent_desc)

    def status_phase_text(self) -> Text | None:
        if self.thinking_stream_active:
            return Text(STATUS_THINKING_TEXT, style=ThemeKey.STATUS_TEXT)
        if self.status_composing:
            return Text(STATUS_COMPOSING_TEXT, style=ThemeKey.STATUS_TEXT)
        if self.task_active:
            return Text(STATUS_RUNNING_TEXT, style=ThemeKey.STATUS_TEXT)
        return None

    def set_tool_activity(self, tool_call_id: str, tool_name: str, arguments: str = "") -> None:
        activity = self.tool_activities.get(tool_call_id)
        if activity is None:
            self.tool_activities[tool_call_id] = _SubAgentToolActivity(tool_name=tool_name, arguments=arguments)
            return
        activity.tool_name = tool_name
        activity.arguments = arguments
        activity.status = None

    def finish_tool_activity(self, tool_call_id: str, tool_name: str, status: str) -> None:
        activity = self.tool_activities.get(tool_call_id)
        if activity is None:
            activity = _SubAgentToolActivity(tool_name=tool_name)
            self.tool_activities[tool_call_id] = activity
        activity.status = status

    def compact_tool_activity_items(
        self,
        max_lines: int = SUB_AGENT_TOOL_ACTIVITY_MAX_LINES,
        *,
        message_target_label: Callable[[str], str] | None = None,
    ) -> list[_CompactToolActivityLine]:
        activities = list(self.tool_activities.values())
        if not activities:
            return [_CompactToolActivityLine(Text("Initializing…", style=ThemeKey.STATUS_HINT))]
        if len(activities) <= max_lines:
            return [
                _CompactToolActivityLine(
                    activity.render(message_target_label),
                    mark=c_tools.get_tool_mark(activity.tool_name),
                )
                for activity in activities
            ]
        visible_count = max_lines - 1
        hidden_count = len(activities) - visible_count
        return [
            _CompactToolActivityLine(Text(f"… (more {hidden_count} tools)", style=ThemeKey.STATUS_HINT)),
            *(
                _CompactToolActivityLine(
                    activity.render(message_target_label),
                    mark=c_tools.get_tool_mark(activity.tool_name),
                )
                for activity in activities[-visible_count:]
            ),
        ]

    def compact_tool_activity_lines(
        self,
        max_lines: int = SUB_AGENT_TOOL_ACTIVITY_MAX_LINES,
        *,
        message_target_label: Callable[[str], str] | None = None,
    ) -> list[Text]:
        return [
            item.text for item in self.compact_tool_activity_items(max_lines, message_target_label=message_target_label)
        ]

    def expanded_status_activity_text(self) -> str | None:
        if self.status_tool_calls:
            return ", ".join(f"{name} × {count}" for name, count in self.status_tool_calls.items())
        if self.thinking_stream_active:
            started_at = self.thinking_started_at if self.thinking_started_at is not None else time.time()
            return self._status_with_char_count(
                STATUS_THINKING_TEXT,
                self.thinking_char_count,
                elapsed_s=max(0.0, time.time() - started_at),
            )
        if self.status_composing:
            return self._status_with_char_count(STATUS_COMPOSING_TEXT, self.assistant_char_count)
        if self.task_active:
            return STATUS_RUNNING_TEXT
        return None

    def elapsed_s(self) -> float | None:
        if self.task_finished_at is not None and self.task_metadata is not None:
            duration_s = self.task_metadata.task_duration_s
            if duration_s is not None:
                return max(0.0, duration_s)
        if self.task_started_at is None:
            return None
        end = self.task_finished_at if self.task_finished_at is not None else time.time()
        return max(0.0, end - self.task_started_at)

    @staticmethod
    def _status_with_char_count(status: str, char_count: int, *, elapsed_s: float | None = None) -> str:
        details: list[str] = []
        if STATUS_SHOW_BUFFER_LENGTH and char_count > 0:
            details.append(f"{_format_char_count(char_count)} chars")
        if elapsed_s is not None:
            details.append(format_elapsed_compact(elapsed_s))
        if not details:
            return status
        return f"{status} ({' · '.join(details)})"


@dataclass(frozen=True, slots=True)
class _NoticeSpec:
    """How a config-change event turns into a single notice line."""

    build_text: Callable[[Any], str]
    style: str | None = None


# Each builder takes its own concrete event type rather than a lambda over `Any`, so renaming or
# removing a field on one of these events is a type error here instead of a silent format failure.
def _thinking_changed_text(e: events.ThinkingChangedEvent) -> str:
    return f"Thinking changed: {e.previous} -> {e.current}"


def _sub_agent_model_changed_text(e: events.SubAgentModelChangedEvent) -> str:
    return f"{e.sub_agent_type} model: {e.model_display}"


def _compact_model_changed_text(e: events.CompactModelChangedEvent) -> str:
    return f"Compact model: {e.model_display}"


def _config_reloaded_text(e: events.ConfigReloadedEvent) -> str:
    return f"Config reloaded (revision {e.revision}): {e.summary}"


def _fallback_model_config_warn_text(e: events.FallbackModelConfigWarnEvent) -> str:
    def _display(model: str, provider: str | None) -> str:
        return f"{model}@{provider}" if provider else model

    label = f"{e.sub_agent_type} model" if e.sub_agent_type else "Model"
    return (
        f"{label} fallback: {_display(e.from_model, e.from_provider)} -> "
        f"{_display(e.to_model, e.to_provider)} ({e.reason})"
    )


# Config-change events that render as one notice line: event type -> notice text (+ style).
_NOTICE_EVENT_SPECS: dict[type[events.Event], _NoticeSpec] = {
    events.ThinkingChangedEvent: _NoticeSpec(_thinking_changed_text),
    events.SubAgentModelChangedEvent: _NoticeSpec(_sub_agent_model_changed_text),
    events.CompactModelChangedEvent: _NoticeSpec(_compact_model_changed_text),
    events.FallbackModelConfigWarnEvent: _NoticeSpec(_fallback_model_config_warn_text, style="warn"),
    events.ConfigReloadedEvent: _NoticeSpec(_config_reloaded_text),
}


# Commands that manage transient UI state owned by the live terminal — spinner,
# task clock, and terminal title. A tape rebuild repaints scrollback only: those
# globals were never disturbed by the rebuild, so re-emitting them would
# double-apply live state (e.g. restart the task clock or the title blink).
# `end_rebuild` re-derives the final spinner snapshot from the rebuilt state.
_REBUILD_SUPPRESSED_COMMANDS: tuple[type[RenderCommand], ...] = (
    MainTaskStatus,
    SpinnerStart,
    SpinnerStop,
    SpinnerUpdate,
    TaskClockStart,
    TaskClockClear,
    StartTitleBlink,
    StopTitleBlink,
    UpdateTerminalTitlePrefix,
)


class DisplayStateMachine:
    """Simplified, session-aware REPL UI state machine.

    This machine is deterministic because protocol events have explicit streaming
    boundaries (Start/Delta/End): handlers always run with live semantics, and a
    transcript rebuild replays the display's event tape through
    `transition_rebuild`, which reconstructs the same state and filters only the
    transient-UI commands.
    """

    # Event-type -> handler dispatch table, derived from the `_handle_<EventName>`
    # methods after the class body (see module-level assignment).
    _EVENT_HANDLERS: ClassVar[dict[type[events.Event], Callable[..., list[RenderCommand]]]] = {}

    def __init__(
        self,
        detail: TranscriptDetail | None = None,
        *,
        message_target_label: Callable[[str], str] | None = None,
    ) -> None:
        self._message_target_label = message_target_label
        self._sessions: dict[str, _SessionState] = {}
        self._primary_session_id: str | None = None
        self._spinner = SpinnerStatusState()
        self._model_name: str | None = None
        self._session_title: str | None = None
        self._terminal_title_prefix: str | None = None
        self._side_question_pending: dict[str, str] = {}
        self._live_bash_tool_call_ids: set[str] = set()
        self._pending_bash_tool_outputs: dict[str, _PendingBashToolOutput] = {}
        # Compact waits are status-bar-only; the automatic shell completion
        # report prints the single transcript row for the task.
        self._hidden_shell_wait_calls: dict[tuple[str, str], events.ToolCallEvent] = {}
        # Expanded mode buffers calls until their result arrives so concurrent
        # tools (and concurrent sub-agents) commit atomically as paired blocks.
        self._pending_expanded_calls: dict[tuple[str, str], tuple[events.ToolCallEvent, ShellTaskSnapshot | None]] = {}
        self._bash_mode_output_chunks_by_session: dict[str, list[str]] = {}
        self._detail = detail if detail is not None else TranscriptDetail()
        self._pending_sub_agent_results: dict[str, events.ToolResultEvent] = {}
        self._unspawned_sub_agents_by_batch: dict[str, int] = {}
        self._last_time_marker_ts: float | None = None
        self._rebuilding: bool = False
        # Live snapshots survive transcript rebuilds; persisted events cannot restore them.
        self._session_statuses: dict[str, SessionStatus] = {}

    @property
    def _compact(self) -> bool:
        return self._detail.is_compact

    def set_transcript_detail(self, detail: Detail) -> None:
        self._detail.set(detail)

    def _visible(self, e: events.Event, s: _SessionState) -> bool:
        """Whether this event reaches the transcript at the current detail level.

        Same table the renderer consults, asked one layer earlier: these events
        arrive as commands that carry only a summary string, so the renderer has
        no event left to ask about.
        """
        return is_visible(e, detail=self._detail.current, is_sub_agent=s.is_sub_agent)

    def set_model_name(self, model_name: str | None) -> None:
        self._model_name = model_name

    @property
    def terminal_title_prefix(self) -> str | None:
        return self._terminal_title_prefix

    @property
    def session_title(self) -> str | None:
        return self._session_title

    def _reset_sessions(self) -> None:
        self._sessions = {}
        self._primary_session_id = None
        self._spinner.reset()
        self._side_question_pending = {}
        self._terminal_title_prefix = None
        self._live_bash_tool_call_ids = set()
        self._pending_bash_tool_outputs = {}
        self._hidden_shell_wait_calls = {}
        self._pending_expanded_calls = {}
        self._bash_mode_output_chunks_by_session = {}
        self._pending_sub_agent_results = {}
        self._unspawned_sub_agents_by_batch = {}
        self._last_time_marker_ts = None

    def _session(self, session_id: str) -> _SessionState:
        existing = self._sessions.get(session_id)
        if existing is not None:
            return existing
        st = _SessionState(session_id=session_id)
        self._sessions[session_id] = st
        return st

    def _is_primary(self, session_id: str) -> bool:
        return self._primary_session_id == session_id

    def _sub_agent_status_lines(self) -> tuple[SpinnerStatusLine, ...]:
        # Agents waiting on the user surface first; the rest keep spawn order.
        ordered = sorted(
            (session for session in self._sessions.values() if session.is_sub_agent),
            key=lambda session: not session.pending_interactions,
        )
        if not self._compact:
            lines = [
                SpinnerStatusLine(
                    text=r_status.DynamicText(lambda session=session: self._expanded_sub_agent_status_line(session)),
                    session_id=session.session_id,
                )
                for session in ordered
                if session.task_active
            ]
            if len(lines) <= SUB_AGENT_STATUS_MAX_LINES:
                return tuple(lines)
            hidden = len(lines) - SUB_AGENT_STATUS_MAX_LINES
            return tuple(
                [
                    *lines[:SUB_AGENT_STATUS_MAX_LINES],
                    SpinnerStatusLine(
                        text=Text(format_more_lines_indicator(hidden), style=ThemeKey.STATUS_HINT),
                    ),
                ]
            )

        sessions = [session for session in ordered if not session.compact_batch_flushed]
        terminal_lines = _terminal_lines()
        max_lines = max(2, int(terminal_lines * SUB_AGENT_STATUS_MAX_HEIGHT_RATIO))
        terminal_summary_lines = {
            # An empty result adds no row: a blank status row would be dropped later
            # and shift the per-row styling of everything below it.
            session.session_id: c_sub_agent.format_compact_result_summary(session.result_summary).splitlines()[
                : c_sub_agent.COMPACT_RESULT_MAX_LINES
            ]
            for session in sessions
            if session.terminal_status is not None
        }
        tool_line_limit = 2
        for candidate in range(SUB_AGENT_TOOL_ACTIVITY_MAX_LINES, 1, -1):
            required_lines = sum(
                1 + len(terminal_summary_lines[session.session_id])
                if session.terminal_status is not None
                else 1 + len(session.compact_tool_activity_lines(candidate))
                for session in sessions
            )
            if required_lines <= max_lines:
                tool_line_limit = candidate
                break

        groups: list[list[SpinnerStatusLine]] = []
        for session in sessions:
            group = [
                SpinnerStatusLine(
                    text=r_status.DynamicText(lambda session=session: self._sub_agent_status_line(session)),
                    session_id=session.session_id,
                    sub_agent_animated=session.terminal_status is None and not session.pending_interactions,
                )
            ]
            if session.terminal_status is not None:
                # The result is final here, so its line count is known: give each
                # line its own status row, with only the first carrying the marker.
                summary_lines = terminal_summary_lines[session.session_id]
                group.extend(
                    SpinnerStatusLine(
                        text=Text(
                            summary_line,
                            style=ThemeKey.TOOL_RESULT,
                            no_wrap=True,
                            overflow="ellipsis",
                        ),
                        session_id=session.session_id,
                        sub_agent_continuation=True,
                        continuation_leading=index == 0,
                    )
                    for index, summary_line in enumerate(summary_lines)
                )
            else:
                group.extend(
                    SpinnerStatusLine(
                        text=item.text,
                        session_id=session.session_id,
                        sub_agent_continuation=True,
                        continuation_mark=item.mark,
                    )
                    for item in session.compact_tool_activity_items(
                        tool_line_limit, message_target_label=self._message_target_label
                    )
                )
            groups.append(group)

        if not groups:
            return ()

        total_lines = sum(len(group) for group in groups)
        if total_lines <= max_lines:
            return tuple(line for group in groups for line in group)

        visible: list[SpinnerStatusLine] = []
        visible_groups = 0
        for group in groups:
            reserved_lines = 0 if not visible else 1
            if len(visible) + len(group) > max_lines - reserved_lines:
                break
            visible.extend(group)
            visible_groups += 1
        hidden = len(groups) - visible_groups
        if hidden and len(visible) < max_lines:
            visible.append(
                SpinnerStatusLine(
                    text=Text(f"… {hidden} more {'agent' if hidden == 1 else 'agents'}", style=ThemeKey.STATUS_HINT),
                )
            )
        return tuple(visible)

    @staticmethod
    def _sub_agent_status_line(session: _SessionState) -> Text:
        title = session.status_title()
        description = session.status_description()
        line = Text(no_wrap=True, overflow="ellipsis")
        line.append(title, style=ThemeKey.STATUS_TEXT_BOLD)
        if description:
            line.append(" ", style=ThemeKey.STATUS_TEXT)
            description_start = len(line)
            line.append(description, style=ThemeKey.STATUS_TEXT)
            line.stylize("italic", description_start, len(line))

        if model := format_model_with_effort(session.model_label or session.model_id, session.effort):
            line.append(f" · {model}", style=ThemeKey.STATUS_HINT)

        tool_count = len(session.tool_call_ids)
        if tool_count:
            suffix = "tool" if tool_count == 1 else "tools"
            line.append(f" · {tool_count} {suffix}", style=ThemeKey.STATUS_HINT)

        if session.terminal_status is not None:
            if session.terminal_status == "success":
                line.append(" ")
                line.append("✓", style=ThemeKey.METADATA_GREEN)
            elif session.terminal_status == "error":
                line.append(" ")
                line.append("✗", style=ThemeKey.ERROR_BOLD)
            else:
                line.append(" cancelled", style=ThemeKey.INTERRUPT)
        elif session.pending_interactions:
            line.append(f" · {next(iter(session.pending_interactions.values()))}", style=ThemeKey.WARN)
        elif session.background_status in {"queued", "stopping"}:
            line.append(f" · {session.background_status}", style=ThemeKey.STATUS_HINT)
        else:
            activity = session.status_phase_text()
            if activity:
                line.append(" · ")
                line.append_text(activity)

        elapsed_s = session.elapsed_s()
        if elapsed_s is not None:
            line.append(f" · {format_elapsed_compact(elapsed_s)}", style=ThemeKey.STATUS_HINT)
        return line

    @staticmethod
    def _expanded_sub_agent_status_line(session: _SessionState) -> Text:
        title = session.status_title()
        description = session.status_description()
        line = Text(title, style=ThemeKey.STATUS_TEXT)
        if description:
            line.append(" ", style=ThemeKey.STATUS_TEXT)
            description_start = len(line)
            line.append(description, style=ThemeKey.STATUS_TEXT)
            line.stylize("italic", description_start, len(line))
        if model := format_model_with_effort(session.model_label or session.model_id, session.effort):
            line.append(f" · {model}", style=ThemeKey.STATUS_HINT)
        if session.pending_interactions:
            line.append(f" · {next(iter(session.pending_interactions.values()))}", style=ThemeKey.STATUS_HINT)
        if session.background_status in {"queued", "stopping"}:
            line.append(f" · {session.background_status}", style=ThemeKey.STATUS_HINT)
        if session.step_count > 0:
            suffix = "step" if session.step_count == 1 else "steps"
            line.append(f" · {session.step_count} {suffix}", style=ThemeKey.STATUS_HINT)
        activity = session.expanded_status_activity_text()
        if activity:
            line.append(" | ")
            line.append(activity, style=ThemeKey.STATUS_TEXT)
        return line

    def _maybe_finish_sub_agent_batch(self, session: _SessionState) -> list[RenderCommand]:
        state = session.sub_agent_state
        if not self._compact or state is None or session.compact_batch_flushed:
            return []
        batch_id = state.parent_tool_batch_id or session.session_id
        members: list[_SessionState] = []
        flushed_count = 0
        for item in self._sessions.values():
            item_state = item.sub_agent_state
            if item_state is None:
                continue
            if (item_state.parent_tool_batch_id or item.session_id) == batch_id:
                if item.compact_batch_flushed:
                    flushed_count += 1
                else:
                    members.append(item)
        expected = max(
            (item.sub_agent_state.parent_tool_batch_size or 1) for item in members if item.sub_agent_state is not None
        )
        expected = max(0, expected - self._unspawned_sub_agents_by_batch.get(batch_id, 0) - flushed_count)
        if len(members) < expected or any(item.terminal_status is None for item in members):
            return []

        members.sort(key=lambda item: item.sub_agent_state.parent_tool_batch_index or 0)
        summaries: list[SubAgentSummary] = []
        for item in members:
            item_state = item.sub_agent_state
            if item_state is None or item.terminal_status is None:
                continue
            model_label = item.model_label
            if not item.has_execution_model and item.task_metadata is not None:
                model_label = item.task_metadata.model_label
            summaries.append(
                SubAgentSummary(
                    session_id=item.session_id,
                    title=item.status_title(),
                    description=item.status_description(),
                    status=item.terminal_status,
                    model_id=item.model_id,
                    model_label=model_label,
                    effort=item.effort,
                    duration_s=item.elapsed_s(),
                    tool_count=len(item.tool_call_ids),
                    token_count=c_sub_agent.sub_agent_token_count(item.task_metadata),
                    result_summary=item.result_summary,
                )
            )
            item.compact_batch_flushed = True

        return [RenderSubAgentBatchSummary(tuple(summaries))]

    def _side_question_status_lines(self) -> tuple[SpinnerStatusLine, ...]:
        """One extra status row per in-flight `/btw`, carrying its question.

        Its own row rather than a spinner phase: a side question runs *beside*
        the task, so it must not overwrite what the task's status line reports.
        """
        return tuple(
            SpinnerStatusLine(text=self._side_question_status_text(question))
            for question in self._side_question_pending.values()
        )

    @staticmethod
    def _side_question_status_text(question: str) -> Text:
        """Show the side question on one line, truncated to fit the terminal."""
        text = Text(no_wrap=True, overflow="ellipsis")
        text.append(STATUS_SIDE_QUESTION_TEXT, style=ThemeKey.STATUS_TEXT)
        one_line = " ".join(question.split())
        if not one_line:
            return text
        # Rich truncates at the console width, but prompt-toolkit prefixes the
        # spinner outside Rich; budget for it so the ellipsis is not cropped off.
        budget = _terminal_columns() - SIDE_QUESTION_STATUS_RESERVED_CELLS - cell_len(STATUS_SIDE_QUESTION_TEXT) - 1
        if budget > 1 and cell_len(one_line) > budget:
            one_line = set_cell_size(one_line, budget - 1) + "…"
        text.append(f" {one_line}", style=ThemeKey.SIDE_QUESTION_QUESTION)
        return text

    def _spinner_update_commands(self) -> list[RenderCommand]:
        if self._rebuilding:
            # A rebuild filters SpinnerUpdate out (_REBUILD_SUPPRESSED_COMMANDS);
            # computing status lines per taped event dominated large repaints.
            return []
        sub_agent_lines = self._sub_agent_status_lines()
        side_question_lines = self._side_question_status_lines()
        primary = self._sessions.get(self._primary_session_id or "")
        fallback = self._main_status_fallback()
        main_line = SpinnerStatusLine(
            text=Text(fallback, style=ThemeKey.STATUS_TEXT) if fallback else self._spinner.get_status(),
            waiting=bool(fallback)
            or (
                primary is not None
                and self._spinner.is_waiting_for_tasks(primary.active_tool_call_ids, primary.waiting_task_tools)
            ),
        )
        if sub_agent_lines:
            # Background children run beside the main agent, so its own status
            # stays on top; a blocking Agent call is already described by them.
            main_lines = (
                (main_line,)
                if fallback or (self._main_task_active() and not self._spinner.blocked_on_sub_agents())
                else ()
            )
            status_lines = (*main_lines, *sub_agent_lines, *side_question_lines)
        elif side_question_lines and not self._any_task_active():
            # Nothing else is running: the side question is the whole status.
            status_lines = side_question_lines
        else:
            status_lines = (main_line, *side_question_lines)
        return [
            MainTaskStatus(self._main_task_status()),
            SpinnerUpdate(
                right_text=None if fallback else self._spinner.get_right_text(),
                status_lines=status_lines,
                separator_text=None if fallback else self._spinner.get_separator_text(),
            ),
        ]

    def task_attention(self) -> dict[str, str]:
        return {
            s.session_id: next(iter(s.pending_interactions.values()))
            for s in self._sessions.values()
            if s.pending_interactions
        }

    def _main_task_active(self) -> bool:
        primary = self._sessions.get(self._primary_session_id or "")
        return primary is not None and (primary.task_active or primary.compacting)

    def _main_task_status(self) -> str | None:
        """Bottom footer: attention and active background tasks."""
        status = self._session_statuses.get(self._primary_session_id or "")
        if status is None:
            return None
        agents = status.owned.active_agents
        shells = status.owned.active_shells
        reasons = dict.fromkeys(reason.kind for reason in status.attention)
        labels = {"needs_input": "Needs input", "error": "Error", "paused": "Paused"}
        parts = [labels[reason] for reason in reasons]
        parts.extend(
            f"{count} {noun if count == 1 else noun + 's'} running"
            for count, noun in ((agents, "agent"), (shells, "background shell"))
            if count
        )
        if not parts:
            return None
        # Top-level footer on the L0 grid: mark at column 0, text at column 2.
        return f"{STATUS_TASK_FOOTER_MARK} {' · '.join(parts)}  /tasks"

    def _main_status_fallback(self) -> str | None:
        if self._main_task_active():
            return None
        status = self._session_statuses.get(self._primary_session_id or "")
        if status is None:
            return None
        return {"queued": "Queued", "waiting_agents": "Waiting for agents"}.get(status.execution)

    def _handle_SessionStatusEvent(self, e: events.SessionStatusEvent, *, s: _SessionState) -> list[RenderCommand]:
        self._session_statuses[e.session_id] = e.status
        if self._any_task_active() or self._side_question_pending:
            return [SpinnerStart(), *self._spinner_update_commands()]
        return self._spinner_stop_commands()

    def _handle_UserInteractionRequestEvent(
        self, e: events.UserInteractionRequestEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        s.pending_interactions[e.request_id] = "Needs input"
        return self._spinner_update_commands()

    def _handle_UserInteractionResolvedEvent(
        self, e: events.UserInteractionResolvedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        s.pending_interactions.pop(e.request_id, None)
        return self._spinner_update_commands()

    def _handle_UserInteractionCancelledEvent(
        self, e: events.UserInteractionCancelledEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        s.pending_interactions.pop(e.request_id, None)
        return self._spinner_update_commands()

    def _render_config_notice(self, e: events.Event, *, s: _SessionState) -> list[RenderCommand]:
        """Handler shared by every event in `_NOTICE_EVENT_SPECS`."""
        if isinstance(e, events.ConfigReloadedEvent) and e.summary == "no model changes":
            return []
        spec = _NOTICE_EVENT_SPECS[type(e)]
        cmds: list[RenderCommand] = [
            RenderNotice(
                events.NoticeEvent(session_id=e.session_id, content=spec.build_text(e), style=spec.style),
            )
        ]
        if isinstance(e, events.FallbackModelConfigWarnEvent) and s.is_sub_agent and e.execution_model is not None:
            model = e.execution_model
            s.model_id = model.model_id
            s.model_label = model.model_label
            s.effort = model.effort
            s.has_execution_model = True
            cmds.extend(self._spinner_update_commands())
        return cmds

    def show_sigint_exit_toast(self) -> list[RenderCommand]:
        self._spinner.set_toast_status(SIGINT_DOUBLE_PRESS_EXIT_TEXT)
        return self._spinner_update_commands()

    def clear_sigint_exit_toast(self) -> list[RenderCommand]:
        self._spinner.set_toast_status(None)
        return self._spinner_update_commands()

    def toggle_diff_preference(self) -> None:
        self._detail.toggle_diffs()

    def begin_rebuild(self) -> list[RenderCommand]:
        # A rebuild repaints the terminal view from the display's event tape; clear
        # session state so it is reconstructed from the taped events.
        primary_session_id = self._primary_session_id
        self._reset_sessions()
        self._primary_session_id = primary_session_id
        self._rebuilding = True
        return [MainTaskStatus(None), SpinnerStop(), PrintBlankLine()]

    def end_rebuild(self, *, drop_dangling_tasks: bool = False) -> list[RenderCommand]:
        """Restore the bottom UI from the rebuilt state after a tape rebuild.

        Task clock and terminal title are process globals the rebuild never
        disturbed, so only the spinner (stopped by ``begin_rebuild``) needs
        to be re-derived here.

        ``drop_dangling_tasks`` is set when the rebuild replayed *persisted*
        history: an in-flight turn's events arrive through the live stream
        after the rebuild, and completed/interrupted turns replay their own
        terminal events, so anything still "active" here is a dangler from a
        session killed mid-turn (e.g. process termination). Clearing it
        keeps the spinner and sub-agent status rows from sticking forever.
        Repaints from the display's own tape (toggle/refresh) must NOT drop —
        their tape does include the live turn.
        """
        self._rebuilding = False
        flushed: list[RenderCommand] = []
        if drop_dangling_tasks:
            flushed.extend(self._flush_pending_expanded_calls())
            for session in self._sessions.values():
                session.task_active = False
                session.compacting = False
        if not self._any_task_active() and not self._side_question_pending:
            return [*flushed, MainTaskStatus(self._main_task_status()), SpinnerStop()]
        return [*flushed, SpinnerStart(), *self._spinner_update_commands()]

    def _flush_pending_expanded_calls(self, session_id: str | None = None) -> list[RenderCommand]:
        """Emit orphaned deferred calls for `session_id` (or all sessions) in arrival order."""
        if not self._pending_expanded_calls:
            return []
        cmds: list[RenderCommand] = []
        remaining: dict[tuple[str, str], tuple[events.ToolCallEvent, ShellTaskSnapshot | None]] = {}
        for key, value in self._pending_expanded_calls.items():
            call_session_id, _ = key
            if session_id is None or call_session_id == session_id:
                call_event, shell_task = value
                cmds.append(RenderToolCall(call_event, shell_task=shell_task))
            else:
                remaining[key] = value
        self._pending_expanded_calls = remaining
        return cmds

    def _any_task_active(self) -> bool:
        """Whether the spinner has a running task to report."""
        return (
            self._main_task_active()
            or self._main_status_fallback() is not None
            or bool(self._bash_mode_output_chunks_by_session)
            or any(s.is_sub_agent and s.task_active for s in self._sessions.values())
        )

    def _spinner_stop_commands(self) -> list[RenderCommand]:
        """End-of-task spinner handling: stop it unless something else needs it.

        Every main-agent task-end path goes through here rather than emitting
        `SpinnerStop` directly, because activity that outlives the task — today a
        pending `/btw` answer — still has a status row to animate.
        """
        if self._side_question_pending or self._any_task_active():
            return self._spinner_update_commands()
        return [MainTaskStatus(self._main_task_status()), SpinnerStop()]

    def transition_rebuild(self, event: events.Event) -> list[RenderCommand]:
        """Re-run a taped event to rebuild the transcript.

        Handlers run with live semantics so every piece of session/spinner
        bookkeeping is reconstructed exactly as the live pass built it; only
        transient-UI commands are dropped (see ``_REBUILD_SUPPRESSED_COMMANDS``).
        """
        if isinstance(event, events.SessionStatusEvent):
            return []
        cmds = self._transition(event)
        return [cmd for cmd in cmds if not isinstance(cmd, _REBUILD_SUPPRESSED_COMMANDS)]

    def handles(self, event_type: type[events.Event]) -> bool:
        """Whether this event type produces display state or output (tape criterion)."""
        return event_type in self._EVENT_HANDLERS

    def transition(self, event: events.Event) -> list[RenderCommand]:
        # Self-heal: a rebuild that died mid-loop never ran end_rebuild; the
        # flag must not keep suppressing live spinner updates forever.
        self._rebuilding = False
        return self._transition(event)

    def _transition(self, event: events.Event) -> list[RenderCommand]:
        session_id = getattr(event, "session_id", "__app__")
        s = self._session(session_id)
        handler = self._EVENT_HANDLERS.get(type(event))
        if handler is None:
            return []
        cmds = handler(self, event, s=s)
        if not self._compact and cmds:
            marker = self._maybe_time_marker(event.timestamp, cmds)
            if marker is not None:
                cmds.insert(0, marker)
        return cmds

    def _maybe_time_marker(self, timestamp: float, cmds: list[RenderCommand]) -> RenderTimeMarker | None:
        """Emit a coarse clock label when the event opens the first visible block of a 5-minute bucket."""
        if not any(isinstance(cmd, _TIME_MARKER_TRIGGER_COMMANDS) for cmd in cmds):
            return None
        prev_ts = self._last_time_marker_ts
        if prev_ts is not None and int(timestamp // TIME_MARKER_INTERVAL_S) == int(prev_ts // TIME_MARKER_INTERVAL_S):
            return None
        self._last_time_marker_ts = timestamp
        return RenderTimeMarker(label=_format_time_marker_label(timestamp))

    def _handle_WelcomeEvent(self, e: events.WelcomeEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        # WelcomeEvent marks (or reaffirms) the current interactive session.
        # If the session id changes (e.g., /new creates a new session), clear
        # routing state so subsequent streamed events are not dropped.
        if self._primary_session_id is not None and self._primary_session_id != e.session_id:
            status = self._session_statuses.get(e.session_id)
            self._session_statuses = {e.session_id: status} if status is not None else {}
            self._reset_sessions()
            self._session(e.session_id)
        self._primary_session_id = e.session_id
        self._session_title = e.title
        cmds.append(RenderWelcome(e))
        cmds.append(
            UpdateTerminalTitlePrefix(
                prefix=self._terminal_title_prefix,
                model_name=self._model_name,
                session_title=self._session_title,
            )
        )
        cmds.append(MainTaskStatus(self._main_task_status()))
        return cmds

    def _handle_ShellTasksUpdatedEvent(
        self, e: events.ShellTasksUpdatedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        s.shell_tasks = {task.task_id: task for task in e.tasks if task.session_id == e.session_id}
        if s.is_sub_agent:
            return []
        if self._primary_session_id is None:
            self._primary_session_id = e.session_id
        if not self._is_primary(e.session_id):
            return []
        if s.background_tasks is not None:
            return []
        return [MainTaskStatus(self._main_task_status())]

    def _handle_BackgroundTasksUpdatedEvent(
        self, e: events.BackgroundTasksUpdatedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        tasks = {task.ref.task_id: task for task in e.tasks if task.ref.owner_session_id == e.session_id}
        previous = s.background_tasks or {}
        s.background_tasks = tasks
        if self._primary_session_id is None:
            self._primary_session_id = e.session_id
        cmds: list[RenderCommand] = [BackgroundTasksStatus(e)]
        latest: dict[str, BackgroundTaskSnapshot] = {}
        completed_to_render: list[_SessionState] = []
        for task in sorted(tasks.values(), key=lambda item: item.started_at):
            if task.result is not None and task.result.metadata is not None:
                cmds.extend(
                    self._handle_TaskMetadataEvent(
                        events.TaskMetadataEvent(
                            session_id=e.session_id,
                            metadata=TaskMetadataItem(
                                background_task_id=task.ref.task_id, sub_agent_task_metadata=[task.result.metadata]
                            ),
                        ),
                        s=s,
                    )
                )
            if task.ref.kind == "agent" and (
                task.ref.session_id is not None or task.status not in ACTIVE_TASK_STATUSES
            ):
                latest[task.ref.session_id or f"task:{task.ref.task_id}"] = task
        for task in previous.values():
            child_id = task.ref.session_id or f"task:{task.ref.task_id}"
            if task.ref.kind == "agent" and child_id not in latest:
                child = self._sessions.get(child_id)
                if child is not None:
                    if (
                        task.ended_at is not None
                        and child.task_started_at is not None
                        and child.task_started_at > task.ended_at
                    ):
                        continue
                    child.task_active = False
                    child.compact_batch_flushed = True
        for child_id, task in latest.items():
            child = self._session(child_id)
            if (
                task.ended_at is not None
                and child.task_started_at is not None
                and child.task_started_at > task.ended_at
            ):
                continue
            if child.sub_agent_state is None:
                child.sub_agent_state = SubAgentState(
                    sub_agent_type=task.agent_type or "agent",
                    sub_agent_desc=task.description,
                    sub_agent_prompt="",
                    parent_tool_batch_id=task.parent_tool_batch_id,
                    parent_tool_batch_index=task.parent_tool_batch_index,
                    parent_tool_batch_size=task.parent_tool_batch_size,
                )
            child.parent_session_id = e.session_id
            child.task_started_at = task.started_at
            child.task_finished_at = task.ended_at
            child.background_status = task.status
            if task.result is not None and task.result.metadata is not None:
                child.task_metadata = task.result.metadata
                child.model_id = child.model_id or task.result.metadata.model_name
            active = task.status in ACTIVE_TASK_STATUSES
            child.task_active = active
            if active:
                child.terminal_status = None
                child.compact_batch_flushed = False
            else:
                child.pending_interactions.clear()
                if not child.task_result.strip() or is_cancelled_task_result(child.task_result):
                    child.terminal_status = (
                        "success" if task.status == "completed" else "aborted" if task.status == "stopped" else "error"
                    )
                    if task.result is not None and task.result.error:
                        child.terminal_status = "error"
                    result_text = (task.result.text or task.result.summary or "") if task.result is not None else ""
                    child.result_summary = (
                        c_sub_agent.extract_result_summary(result_text) if result_text.strip() else task.status
                    )
                child.clear_status_activity()
                if e.restore_only and (
                    e.restore_before is None or (task.ended_at is not None and task.ended_at <= e.restore_before)
                ):
                    child.compact_batch_flushed = True
                else:
                    completed_to_render.append(child)
        # Reconcile every member before deciding whether a batch can flush.
        # A newer completion may precede an older, restored one in this list.
        for child in completed_to_render:
            cmds.extend(self._maybe_finish_sub_agent_batch(child))
        if self._any_task_active() or self._side_question_pending:
            cmds.append(SpinnerStart())
            cmds.extend(self._spinner_update_commands())
        else:
            cmds.extend(self._spinner_stop_commands())
        return cmds

    def _handle_TaskControlResultEvent(
        self, e: events.TaskControlResultEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        return [RenderTaskControlResult(e)]

    def _handle_OperationFinishedEvent(
        self, e: events.OperationFinishedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        if e.operation_type not in {"stop_sub_agents", "stop_all_tasks"}:
            return []
        success = e.status == "completed"
        if e.operation_type == "stop_all_tasks":
            content = (
                "Session tasks stopped. Queued messages cleared."
                if success
                else f"Stopping session tasks {e.status}: {e.error_message or 'operation did not complete'}"
            )
        else:
            content = (
                "Child agents stopped."
                if success
                else f"Stopping child agents {e.status}: {e.error_message or 'operation did not complete'}"
            )
        return [RenderNotice(events.NoticeEvent(session_id=e.session_id, content=content, is_error=not success))]

    def _handle_WelcomeContextEvent(self, e: events.WelcomeContextEvent, *, s: _SessionState) -> list[RenderCommand]:
        del s
        if self._primary_session_id not in (None, e.session_id):
            return []
        return [RenderWelcomeContext(e)]

    def _handle_UserMessageEvent(self, e: events.UserMessageEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if not self._visible(e, s):
            return []
        if s.is_sub_agent and e.source not in {"peer_message", "task_completion"}:
            return []
        if not s.is_sub_agent and self._primary_session_id not in (None, e.session_id):
            # Another top-level session's input (a peer's) is not part of this view.
            return []
        cmds.append(RenderUserMessage(e))
        return cmds

    def _handle_BashCommandStartEvent(
        self, e: events.BashCommandStartEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            return []
        self._bash_mode_output_chunks_by_session[e.session_id] = []
        self._spinner.enter_running()
        cmds.append(TaskClockStart())
        cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())

        cmds.append(RenderBashCommandStart(e))
        return cmds

    def _handle_BashCommandOutputDeltaEvent(
        self, e: events.BashCommandOutputDeltaEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            return []
        chunks = self._bash_mode_output_chunks_by_session.get(e.session_id)
        if chunks is not None and e.content:
            chunks.append(e.content)
        cmds.append(AppendBashCommandOutput(e))
        return cmds

    def _handle_BashCommandEndEvent(self, e: events.BashCommandEndEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            return []
        cmds.append(RenderBashCommandEnd(e))

        buffered_chunks = self._bash_mode_output_chunks_by_session.pop(e.session_id, [])
        final_result = "".join(buffered_chunks).rstrip("\n")
        if e.cancelled:
            final_result = f"{final_result}\nCommand cancelled" if final_result else "Command cancelled"
        elif e.exit_code not in (None, 0):
            final_result = (
                f"{final_result}\nCommand exited with code {e.exit_code}"
                if final_result
                else f"Command exited with code {e.exit_code}"
            )

        cmds.append(
            RenderToolResult(
                event=events.ToolResultEvent(
                    session_id=e.session_id,
                    tool_call_id=f"bash-mode:{e.session_id}:{e.timestamp}",
                    tool_name=tools.BASH,
                    result=final_result,
                    status="aborted" if e.cancelled else "success",
                ),
                is_sub_agent_session=False,
            )
        )

        self._spinner.enter_waiting()
        cmds.append(TaskClockClear())
        cmds.append(SpinnerStop())
        cmds.extend(self._spinner_update_commands())

        return cmds

    def _handle_TaskStartEvent(self, e: events.TaskStartEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if e.sub_agent_state is None and not s.is_sub_agent and self._primary_session_id not in (None, e.session_id):
            # A session switch arrives as WelcomeEvent; a foreign top-level turn
            # (a peer's) must never take over this view.
            return cmds
        s.sub_agent_state = e.sub_agent_state
        if s.compact_batch_flushed and s.sub_agent_state is not None:
            # A wake after the original batch closed is an independent task.
            s.sub_agent_state = s.sub_agent_state.model_copy(
                update={"parent_tool_batch_id": None, "parent_tool_batch_index": None, "parent_tool_batch_size": None}
            )
        s.parent_session_id = e.parent_session_id
        s.model_id = e.model_id
        s.model_label = e.model_label
        s.effort = e.effort
        # Replayed starts can carry a session model ID without candidate info.
        s.has_execution_model = "model_label" in e.model_fields_set
        s.task_active = True
        s.pending_interactions.clear()
        s.waiting_task_tools.clear()
        s.task_started_at = e.timestamp
        s.task_finished_at = None
        s.terminal_status = None
        s.task_result = ""
        s.sub_agent_assistant_content.clear()
        s.sub_agent_assistant_end = None
        s.result_summary = ""
        s.task_metadata = None
        s.tool_call_ids = set()
        s.compact_batch_flushed = False
        pending_result = self._pending_sub_agent_results.pop(e.session_id, None)
        if pending_result is not None:
            s.task_metadata = pending_result.task_metadata
            if pending_result.status in ("error", "aborted"):
                s.task_active = False
                s.task_finished_at = pending_result.timestamp
                s.terminal_status = pending_result.status
                s.task_result = pending_result.result
                s.result_summary = c_sub_agent.extract_result_summary(pending_result.result)
        s.step_count = 0
        s.clear_status_activity()
        if not s.is_sub_agent:
            self._primary_session_id = e.session_id
            cmds.append(TaskClockStart())
            self._terminal_title_prefix = "◐"
            cmds.append(
                StartTitleBlink(
                    model_name=self._model_name,
                    session_title=self._session_title,
                )
            )

        cmds.append(SpinnerStart())
        cmds.append(RenderTaskStart(e))
        if s.is_sub_agent and s.terminal_status is not None:
            cmds.extend(self._maybe_finish_sub_agent_batch(s))
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_CompactionStartEvent(self, e: events.CompactionStartEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        s.compacting = True
        if e.reason == "handoff":
            self._spinner.clear_tool_calls()
            self._spinner.set_reasoning_status(STATUS_HANDOFF_TEXT)
        else:
            self._spinner.enter_compacting()
        if not s.task_active:
            cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_CompactionEndEvent(self, e: events.CompactionEndEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        s.compacting = False
        if e.reason != "handoff" and not e.aborted and not s.is_sub_agent and self._is_primary(e.session_id):
            self._spinner.notify_compaction()
        self._spinner.enter_waiting()
        if not s.task_active:
            cmds.extend(self._spinner_stop_commands())
        else:
            cmds.extend(self._spinner_update_commands())
        if e.summary and not e.aborted and self._visible(e, s):
            if e.reason == "handoff":
                cmds.append(RenderHandoff(summary=e.summary, session_id=e.session_id))
            else:
                kept_brief = tuple((item.item_type, item.count, item.preview) for item in e.kept_items_brief)
                cmds.append(
                    RenderCompactionSummary(summary=e.summary, kept_items_brief=kept_brief, session_id=e.session_id)
                )
        return cmds

    def _handle_ForkSummaryEvent(self, e: events.ForkSummaryEvent, *, s: _SessionState) -> list[RenderCommand]:
        del s
        return [
            RenderForkSummary(
                summary=e.summary,
                source_message_count=e.source_message_count,
                tokens_before=e.tokens_before,
                cache_hit_rate=e.cache_hit_rate,
            )
        ]

    def _handle_ForkCacheHitRateEvent(
        self, e: events.ForkCacheHitRateEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            return []
        if not self._is_primary(e.session_id):
            return []
        cmds.append(
            RenderForkCacheHitRate(
                fork_label=e.fork_label,
                cache_read_tokens=e.cache_read_tokens,
                cache_creation_tokens=e.cache_creation_tokens,
                input_tokens=e.input_tokens,
                cache_hit_rate=e.cache_hit_rate,
                fallback_used=e.fallback_used,
            )
        )
        return cmds

    def _handle_RewindEvent(self, e: events.RewindEvent, *, s: _SessionState) -> list[RenderCommand]:
        # Legacy: RewindEntry is no longer written; kept so old sessions replay.
        cmds: list[RenderCommand] = []
        cmds.append(
            RenderRewind(
                checkpoint_id=e.checkpoint_id,
                note=e.note,
                rationale=e.rationale,
                original_user_message=e.original_user_message,
                messages_discarded=e.messages_discarded,
            )
        )
        return cmds

    def _handle_DeveloperMessageEvent(
        self, e: events.DeveloperMessageEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        cmds.append(RenderDeveloperMessage(e))
        return cmds

    def _handle_SessionTitleChangedEvent(
        self, e: events.SessionTitleChangedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        self._session_title = e.title
        cmds.append(
            UpdateTerminalTitlePrefix(
                prefix=self._terminal_title_prefix,
                model_name=self._model_name,
                session_title=self._session_title,
            )
        )
        return cmds

    def _handle_NoticeEvent(self, e: events.NoticeEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        cmds.append(RenderNotice(e))
        return cmds

    def _handle_AwaySummaryEvent(self, e: events.AwaySummaryEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        cmds.append(RenderAwaySummary(e))
        return cmds

    def _handle_AwaySummaryStartEvent(
        self, e: events.AwaySummaryStartEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        del e
        cmds: list[RenderCommand] = []
        self._spinner.enter_recapping()
        if not s.task_active:
            cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_AwaySummaryEndEvent(self, e: events.AwaySummaryEndEvent, *, s: _SessionState) -> list[RenderCommand]:
        del e
        cmds: list[RenderCommand] = []
        self._spinner.enter_waiting()
        if not s.task_active:
            cmds.append(SpinnerStop())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_SideQuestionStartEvent(
        self, e: events.SideQuestionStartEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        idle = not self._side_question_pending and not self._any_task_active()
        self._side_question_pending[e.request_id] = e.question
        if idle:
            cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_SideQuestionEvent(self, e: events.SideQuestionEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = [RenderSideQuestion(e)]
        cmds.extend(self._clear_side_question(e.request_id))
        return cmds

    def _handle_SideQuestionFailedEvent(
        self, e: events.SideQuestionFailedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cancelled = e.error == "Cancelled by /stop"
        cmds: list[RenderCommand] = [
            RenderNotice(
                events.NoticeEvent(
                    session_id=e.session_id,
                    content="Side question cancelled." if cancelled else f"Side question failed: {e.error}",
                    is_error=not cancelled,
                )
            )
        ]
        cmds.extend(self._clear_side_question(e.request_id))
        return cmds

    def _clear_side_question(self, request_id: str) -> list[RenderCommand]:
        """Drop a pending row. No-op on replay, which has no pending rows."""
        if self._side_question_pending.pop(request_id, None) is None:
            return []
        if not self._side_question_pending and not self._any_task_active():
            # Stop rather than refresh: a trailing SpinnerUpdate would restore
            # the "esc to interrupt" hint the stop just cleared.
            return [SpinnerStop()]
        return self._spinner_update_commands()

    def _handle_SessionStatsEvent(self, e: events.SessionStatsEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        cmds.append(RenderSessionStats(e))
        return cmds

    def _handle_ContextUsageEvent(self, e: events.ContextUsageEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        cmds.append(RenderContextUsage(e))
        return cmds

    def _handle_OperationRejectedEvent(
        self, e: events.OperationRejectedEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        cmds.append(
            RenderNotice(
                events.NoticeEvent(
                    session_id=e.session_id,
                    content=(
                        "Operation rejected: session busy "
                        f"(operation={e.operation_type}, active_task_id={e.active_task_id or 'unknown'})"
                    ),
                    is_error=True,
                ),
            )
        )
        return cmds

    def _handle_StepStartEvent(self, e: events.StepStartEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = self._flush_pending_expanded_calls(e.session_id)
        s.active_tool_call_ids.clear()
        s.waiting_task_tools.clear()
        if s.is_sub_agent:
            s.step_count += 1
            s.sub_agent_assistant_content.clear()
            s.sub_agent_assistant_end = None
            s.reset_thinking()
            s.start_status_step()
        else:
            self._spinner.clear_for_new_step()
            self._spinner.enter_waiting()
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_ThinkingStartEvent(self, e: events.ThinkingStartEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            s.start_thinking(e.timestamp)
            cmds.extend(self._spinner_update_commands())
            return cmds
        if not self._is_primary(e.session_id):
            return []
        s.start_thinking(e.timestamp)
        # Ensure the status reflects that reasoning has started even
        # before we receive any deltas.
        self._spinner.enter_thinking()
        # Both detail levels open the stream: expanded writes it to the
        # transcript, compact previews it below the prompt (see the renderer's
        # thinking live tail).
        cmds.append(StartThinkingStream(session_id=e.session_id))
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_ThinkingDeltaEvent(self, e: events.ThinkingDeltaEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            s.append_thinking(e.content, retain_content=not self._compact)
            cmds.extend(self._spinner_update_commands())
            return cmds

        if not self._is_primary(e.session_id):
            return []
        s.append_thinking(e.content)
        self._spinner.set_thinking_buffer_length(s.thinking_char_count)
        cmds.append(AppendThinking(session_id=e.session_id, content=e.content))
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_ThinkingEndEvent(self, e: events.ThinkingEndEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            content = s.finish_thinking()
            if self._visible(e, s) and content.strip():
                cmds.append(RenderSubAgentThinking(e.session_id, content))
            cmds.extend(self._spinner_update_commands())
            return cmds
        if not self._is_primary(e.session_id):
            return []
        s.reset_thinking()
        self._spinner.clear_default_reasoning_status()
        # Closes whichever surface StartThinkingStream opened: the transcript
        # stream in expanded mode, the prompt preview in compact mode.
        cmds.append(EndThinkingStream(session_id=e.session_id))
        cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_AssistantTextStartEvent(
        self, e: events.AssistantTextStartEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = self._flush_pending_expanded_calls(e.session_id)
        if s.is_sub_agent:
            s.status_composing = True
            s.assistant_char_count = 0
            s.sub_agent_assistant_content.clear()
            cmds.extend(self._spinner_update_commands())
            return cmds
        if not self._is_primary(e.session_id):
            return []

        s.assistant_stream_active = True
        s.assistant_char_count = 0
        self._spinner.set_composing(True)
        self._spinner.clear_tool_calls()
        cmds.append(StartAssistantStream(session_id=e.session_id))
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_AssistantTextDeltaEvent(
        self, e: events.AssistantTextDeltaEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            s.assistant_char_count += len(e.content)
            if not self._compact:
                s.sub_agent_assistant_content.append(e.content)
            cmds.extend(self._spinner_update_commands())
            return cmds
        if not self._is_primary(e.session_id):
            return []

        s.assistant_char_count += len(e.content)
        self._spinner.set_buffer_length(s.assistant_char_count)
        cmds.append(AppendAssistant(session_id=e.session_id, content=e.content))
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_AssistantTextEndEvent(
        self, e: events.AssistantTextEndEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            s.status_composing = False
            content = "".join(s.sub_agent_assistant_content)
            s.sub_agent_assistant_content.clear()
            if self._visible(e, s) and content.strip() and e.stop_reason not in {"aborted", "error"}:
                s.sub_agent_assistant_end = e
                cmds.append(RenderSubAgentResponse(e.session_id, content))
            cmds.extend(self._spinner_update_commands())
            return cmds
        if not self._is_primary(e.session_id):
            return []

        s.assistant_stream_active = False
        self._spinner.set_composing(False)
        cmds.append(EndAssistantStream(session_id=e.session_id))
        cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_ResponseCompleteEvent(
        self, e: events.ResponseCompleteEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = self._flush_pending_expanded_calls(e.session_id)
        if s.is_sub_agent:
            s.status_composing = False
            # The live snapshot follows the streamed text end. Providers with
            # no text deltas still need a complete block here.
            streamed = s.sub_agent_assistant_end is not None and s.sub_agent_assistant_end.response_id == e.response_id
            s.sub_agent_assistant_end = None
            s.sub_agent_assistant_content.clear()
            if self._visible(e, s) and e.content.strip() and not streamed:
                cmds.append(RenderSubAgentResponse(e.session_id, e.content))
            return cmds
        if not self._is_primary(e.session_id):
            return []

        # Some providers/models may not emit fine-grained AssistantText* deltas.
        # Render from the final snapshot when no streamed text was received.
        content = e.content
        if content.strip() and s.assistant_char_count == 0:
            if not s.assistant_stream_active:
                s.assistant_stream_active = True
                cmds.append(StartAssistantStream(session_id=e.session_id))
            cmds.append(AppendAssistant(session_id=e.session_id, content=content))
            s.assistant_char_count += len(content)

        # Finalize any active assistant stream to flush pending markdown.
        if s.assistant_stream_active:
            s.assistant_stream_active = False
            cmds.append(EndAssistantStream(session_id=e.session_id))

        self._spinner.set_composing(False)
        cmds.append(SpinnerStart())
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_ToolCallStartEvent(self, e: events.ToolCallStartEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        s.active_tool_call_ids.add(e.tool_call_id)
        # Only the main agent's own tools end its streams. Background tools
        # may arrive between main-agent deltas and must leave them open.
        if self._is_primary(e.session_id):
            if s.assistant_stream_active:
                s.assistant_stream_active = False
                cmds.append(EndAssistantStream(session_id=s.session_id))
            if s.thinking_stream_active:
                s.thinking_stream_active = False
                cmds.append(EndThinkingStream(session_id=s.session_id))

        if s.is_sub_agent:
            s.status_composing = False
            s.set_tool_activity(e.tool_call_id, e.tool_name)
        else:
            self._spinner.set_composing(False)

        # Skip activity state for fast tools on non-streaming models (e.g., Gemini)
        # to avoid flash-and-disappear effect
        if not s.should_skip_tool_activity(e.tool_name):
            tool_active_form = get_tool_active_form(e.tool_name)
            if s.is_sub_agent:
                s.add_status_tool_call(e.tool_call_id, tool_active_form)
            elif is_sub_agent_tool(e.tool_name):
                self._spinner.add_sub_agent_tool_call(e.tool_call_id, tool_active_form)
            else:
                self._spinner.add_tool_call(tool_active_form, e.tool_call_id)

        cmds.extend(self._spinner_update_commands())
        return cmds

    @staticmethod
    def _wait_target_label(s: _SessionState, e: events.ToolCallEvent) -> str:
        task_id = parse_tool_arguments(e.arguments).get("task_id")
        if not isinstance(task_id, str) or not task_id:
            return "background tasks"
        if e.tool_name == tools.MANAGE_SHELL:
            shell = s.shell_tasks.get(task_id)
            label = (shell.description or shell.command) if shell is not None else ""
        else:
            matches = [task for key, task in (s.background_tasks or {}).items() if key.startswith(task_id)]
            label = matches[0].description if len(matches) == 1 else ""
        return " ".join(label.split()) or "background task"

    def _handle_ToolCallEvent(self, e: events.ToolCallEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        s.active_tool_call_ids.add(e.tool_call_id)
        arguments = parse_tool_arguments(e.arguments)
        is_wait = e.tool_name in {tools.MANAGE_TASKS, tools.MANAGE_SHELL} and arguments.get("action") == "wait"
        # A compact shell wait is transient: the status bar names the task while
        # it waits, and the automatic completion report prints the one row.
        hidden_shell_wait = e.tool_name == tools.MANAGE_SHELL and is_wait and self._compact and not s.is_sub_agent
        if hidden_shell_wait:
            self._hidden_shell_wait_calls[(e.session_id, e.tool_call_id)] = e
        if is_wait:
            s.waiting_task_tools.add(e.tool_call_id)
            if not s.is_sub_agent:
                # Name what the main agent waits on, matching its transcript row.
                label = Text(f"Waiting for {self._wait_target_label(s, e)}", style=ThemeKey.STATUS_TEXT)
                self._spinner.add_tool_call(label, e.tool_call_id)
            cmds.extend(self._spinner_update_commands())
        # Same defensive behavior for tool calls that arrive without a
        # preceding ToolCallStartEvent.
        if self._is_primary(e.session_id):
            if s.assistant_stream_active:
                s.assistant_stream_active = False
                cmds.append(EndAssistantStream(session_id=s.session_id))
            if s.thinking_stream_active:
                s.thinking_stream_active = False
                cmds.append(EndThinkingStream(session_id=s.session_id))

        if s.is_sub_agent:
            s.set_tool_activity(e.tool_call_id, e.tool_name, e.arguments)
            s.tool_call_ids.add(e.tool_call_id)
            s.status_composing = False
            s.reset_thinking()

        if not s.is_sub_agent and e.tool_name == tools.BASH and not s.should_skip_tool_activity(e.tool_name):
            activity = c_tools.render_compact_tool_activity(
                e.tool_name,
                e.arguments,
                max_target_chars=None,
                summarize_bash=False,
            )
            self._spinner.add_tool_call(activity, e.tool_call_id)
            cmds.extend(self._spinner_update_commands())
        elif (
            not s.is_sub_agent
            and not self._compact
            and not is_wait
            and e.tool_name not in _IMMEDIATE_EXPANDED_TOOLS
            and not s.should_skip_tool_activity(e.tool_name)
        ):
            activity = c_tools.render_compact_tool_activity(
                e.tool_name,
                e.arguments,
                max_target_chars=60,
                shell_task=e.shell_task,
            )
            self._spinner.add_tool_call(activity, e.tool_call_id)
            cmds.extend(self._spinner_update_commands())

        if e.tool_name == tools.AGENT and not s.should_skip_tool_activity(e.tool_name):
            tool_active_form = get_agent_active_form(e.arguments)
            if s.is_sub_agent:
                s.add_status_tool_call(e.tool_call_id, tool_active_form)
            else:
                self._spinner.add_sub_agent_tool_call(e.tool_call_id, tool_active_form)
        if s.is_sub_agent or e.tool_name == tools.AGENT:
            cmds.extend(self._spinner_update_commands())

        if not s.is_sub_agent and e.tool_name == tools.BASH:
            self._pending_bash_tool_outputs[e.tool_call_id] = _PendingBashToolOutput(
                started_at=e.timestamp,
                arguments=e.arguments,
            )

        if not self._visible(e, s):
            return cmds
        if not (self._compact and not s.is_sub_agent and (e.tool_name == tools.BASH or hidden_shell_wait)):
            shell_task = None
            if e.tool_name == tools.MANAGE_SHELL:
                task_id = arguments.get("task_id")
                if isinstance(task_id, str):
                    hint = e.shell_task
                    shell_task = (
                        hint
                        if hint is not None and hint.session_id == e.session_id and hint.task_id == task_id
                        else s.shell_tasks.get(task_id)
                    )
            if not self._compact and e.tool_name not in _IMMEDIATE_EXPANDED_TOOLS:
                # Defer expanded-mode rendering until ToolResultEvent arrives so
                # concurrent tool calls commit atomically without interleaving.
                self._pending_expanded_calls[(e.session_id, e.tool_call_id)] = (e, shell_task)
            else:
                cmds.append(RenderToolCall(e, shell_task=shell_task))
        return cmds

    def _handle_ToolLongRunningEvent(self, e: events.ToolLongRunningEvent, *, s: _SessionState) -> list[RenderCommand]:
        del s
        if e.tool_name == tools.AGENT:
            return []
        return [
            RenderNotice(
                events.NoticeEvent(
                    session_id=e.session_id,
                    content=f"Warning: {e.tool_name} has been running for {format_elapsed_compact(e.elapsed_seconds)}",
                    style="warn",
                )
            )
        ]

    def _handle_ToolOutputDeltaEvent(self, e: events.ToolOutputDeltaEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent or e.tool_name != tools.BASH:
            return []
        pending = self._pending_bash_tool_outputs.get(e.tool_call_id)
        if pending is None:
            pending = _PendingBashToolOutput(started_at=e.timestamp)
            self._pending_bash_tool_outputs[e.tool_call_id] = pending

        if not pending.streaming_started and e.timestamp - pending.started_at < BASH_STREAM_DELAY_SEC:
            pending.chunks.append(e.content)
            return []

        if not pending.streaming_started:
            pending.streaming_started = True
            self._live_bash_tool_call_ids.add(e.tool_call_id)
            for chunk in pending.chunks:
                cmds.append(
                    AppendBashCommandOutput(events.BashCommandOutputDeltaEvent(session_id=e.session_id, content=chunk))
                )
            pending.chunks = []

        cmds.append(
            AppendBashCommandOutput(events.BashCommandOutputDeltaEvent(session_id=e.session_id, content=e.content))
        )
        return cmds

    def _handle_ToolResultEvent(self, e: events.ToolResultEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        call_key = (e.session_id, e.tool_call_id)
        hidden_wait_call = self._hidden_shell_wait_calls.pop(call_key, None)
        pending_expanded_call = self._pending_expanded_calls.pop(call_key, None)
        s.waiting_task_tools.discard(e.tool_call_id)
        s.active_tool_call_ids.discard(e.tool_call_id)
        if isinstance(e.ui_extra, ShellTaskUIExtra):
            s.shell_tasks.update((task.task_id, task) for task in e.ui_extra.tasks if task.session_id == e.session_id)
        linked_sub_agent: _SessionState | None = None
        if isinstance(e.ui_extra, SessionIdUIExtra):
            linked_sub_agent = self._session(e.ui_extra.session_id)
            linked_sub_agent.parent_session_id = e.session_id
            if linked_sub_agent.sub_agent_state is None:
                self._pending_sub_agent_results[e.ui_extra.session_id] = e
        pending = self._pending_bash_tool_outputs.pop(e.tool_call_id, None)
        if s.is_sub_agent:
            s.finish_status_tool_call(e.tool_call_id)
            s.finish_tool_activity(e.tool_call_id, e.tool_name, e.status)
            cmds.extend(self._spinner_update_commands())
        elif is_sub_agent_tool(e.tool_name):
            self._spinner.finish_sub_agent_tool_call(e.tool_call_id)
            if e.is_error and isinstance(e.ui_extra, SessionIdUIExtra):
                failed_sub_session = self._sessions.get(e.ui_extra.session_id)
                if failed_sub_session is not None and failed_sub_session.is_sub_agent:
                    failed_sub_session.task_active = False
                    failed_sub_session.clear_status_activity()
            cmds.extend(self._spinner_update_commands())
        else:
            self._spinner.finish_tool_call(e.tool_call_id)
            cmds.extend(self._spinner_update_commands())

        if e.tool_name == tools.BASH and e.tool_call_id in self._live_bash_tool_call_ids:
            self._live_bash_tool_call_ids.discard(e.tool_call_id)
            cmds.append(
                RenderBashCommandEnd(
                    events.BashCommandEndEvent(
                        session_id=e.session_id,
                        cancelled=e.status == "aborted",
                    )
                )
            )
        elif pending is not None:
            self._live_bash_tool_call_ids.discard(e.tool_call_id)

        if e.tool_name == tools.AGENT and linked_sub_agent is not None and linked_sub_agent.sub_agent_state is not None:
            if e.task_metadata is not None:
                linked_sub_agent.task_metadata = e.task_metadata
            if linked_sub_agent.terminal_status is None and e.status in ("error", "aborted"):
                linked_sub_agent.task_active = False
                linked_sub_agent.task_finished_at = e.timestamp
                linked_sub_agent.terminal_status = e.status
                linked_sub_agent.task_result = e.result
                linked_sub_agent.result_summary = c_sub_agent.extract_result_summary(e.result)
            cmds.extend(self._maybe_finish_sub_agent_batch(linked_sub_agent))
            cmds.extend(self._spinner_update_commands())
        elif e.tool_name == tools.AGENT and linked_sub_agent is None and e.is_error and e.response_id:
            self._unspawned_sub_agents_by_batch[e.response_id] = (
                self._unspawned_sub_agents_by_batch.get(e.response_id, 0) + 1
            )
            for candidate in self._sessions.values():
                candidate_state = candidate.sub_agent_state
                if candidate_state is not None and candidate_state.parent_tool_batch_id == e.response_id:
                    cmds.extend(self._maybe_finish_sub_agent_batch(candidate))

        if not self._visible(e, s):
            return cmds

        # Use the renderer's helper so persisted legacy results agree on whether
        # this result will render its own completion row.
        shell_ui = extract_shell_task_ui_extra(e.ui_extra, e.result)
        if hidden_wait_call is not None and (
            not self._compact or e.status != "success" or shell_ui is None or shell_ui.action != "wait"
        ):
            # The result carries no identity of its own, and only a successful
            # compact wait result renders a marked row. Restore the call otherwise.
            wait_tasks = shell_ui.tasks if shell_ui is not None and shell_ui.action == "wait" else []
            task_id = parse_tool_arguments(hidden_wait_call.arguments).get("task_id")
            shell_task = next((task for task in wait_tasks if task.session_id == e.session_id), None)
            if shell_task is None and isinstance(task_id, str):
                shell_task = s.shell_tasks.get(task_id)
            cmds.append(RenderToolCall(hidden_wait_call, shell_task=shell_task))

        if pending_expanded_call is not None and not self._compact:
            call_event, call_shell_task = pending_expanded_call
            resolved_shell_task = call_shell_task
            if call_event.tool_name == tools.MANAGE_SHELL:
                if shell_ui is not None and len(shell_ui.tasks) == 1 and shell_ui.tasks[0].session_id == e.session_id:
                    resolved_shell_task = shell_ui.tasks[0]
                elif resolved_shell_task is None:
                    task_id = parse_tool_arguments(call_event.arguments).get("task_id")
                    if isinstance(task_id, str):
                        resolved_shell_task = s.shell_tasks.get(task_id)
            cmds.append(
                RenderToolBlock(
                    call_event=call_event,
                    result_event=e,
                    is_sub_agent_session=s.is_sub_agent,
                    shell_task=resolved_shell_task,
                )
            )
            return cmds

        if self._compact and not s.is_sub_agent and e.tool_name == tools.BASH:
            cmds.append(RenderCompactToolResult(event=e, arguments=pending.arguments if pending is not None else ""))
        else:
            cmds.append(RenderToolResult(event=e, is_sub_agent_session=s.is_sub_agent))
        return cmds

    def _handle_TaskMetadataEvent(self, e: events.TaskMetadataEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if self._is_primary(e.session_id) and self._spinner.set_sub_agent_costs(e.metadata):
            cmds.extend(self._spinner_update_commands())
        if e.metadata.background_task_id is not None:
            task_id = e.metadata.background_task_id
            # Compact mode reports a background agent once, in its batch summary block.
            if self._compact or task_id in s.rendered_background_metadata:
                return cmds
            s.rendered_background_metadata.add(task_id)
            return [*cmds, RenderTaskMetadata(e)]
        if s.is_sub_agent:
            s.task_metadata = e.metadata.main_agent
        if self._is_primary(e.session_id):
            cmds.append(EndThinkingStream(e.session_id))
            cmds.append(EndAssistantStream(e.session_id))
        if self._compact and not s.is_sub_agent:
            timing = self._turn_timing_command(e)
            if timing is not None:
                cmds.append(timing)
        cmds.append(RenderTaskMetadata(e))
        return cmds

    def _turn_timing_command(self, e: events.TaskMetadataEvent) -> RenderTurnTiming | None:
        """Build the one-line turn timing marker for the compact (brief) view.

        The marker is emitted only when the finished turn has a known duration.
        The expanded view already carries coarse wall-clock time via
        ``RenderTimeMarker``, so this stays a compact-mode affordance.
        """
        duration = e.metadata.main_agent.task_duration_s
        if duration is None:
            return None
        # Derive the start from the metadata end time so the printed span always
        # agrees with the duration. A replayed first TaskStartEvent can carry the
        # session creation time instead of the turn's actual start.
        label = _format_time_marker_label(e.timestamp)
        if duration > 3600:
            label = f"{_format_time_marker_label(e.timestamp - duration)} → {label}"
        return RenderTurnTiming(label=label, duration_s=duration)

    def _handle_TaskFileChangeSummaryEvent(
        self, e: events.TaskFileChangeSummaryEvent, *, s: _SessionState
    ) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if self._is_primary(e.session_id):
            cmds.append(EndThinkingStream(e.session_id))
            cmds.append(EndAssistantStream(e.session_id))
        return cmds

    def _handle_UsageEvent(self, e: events.UsageEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        # UsageEvent is not rendered, but it drives context % display.
        if s.is_sub_agent:
            return []
        if not self._is_primary(e.session_id):
            return []
        self._spinner.set_context_usage(e.usage)
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_CacheHitRateEvent(self, e: events.CacheHitRateEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if s.is_sub_agent:
            return []
        if not self._is_primary(e.session_id):
            return []
        self._spinner.set_cache_hit_rate(e.cache_hit_rate)
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_StepEndEvent(self, e: events.StepEndEvent, *, s: _SessionState) -> list[RenderCommand]:
        return []

    def _handle_TaskFinishEvent(self, e: events.TaskFinishEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = self._flush_pending_expanded_calls(e.session_id)
        s.task_active = False
        s.compacting = False
        s.pending_interactions.clear()
        s.waiting_task_tools.clear()
        s.task_finished_at = e.timestamp
        s.task_result = e.task_result
        s.result_summary = c_sub_agent.extract_result_summary(e.task_result)
        interrupted = s.terminal_status == "aborted" or is_cancelled_task_result(e.task_result)
        s.terminal_status = "aborted" if interrupted else "success"
        s.clear_status_activity()
        if s.is_sub_agent:
            content = s.finish_thinking()
            if content.strip():
                cmds.append(RenderSubAgentThinking(e.session_id, content))
        cmds.append(RenderTaskFinish(e, interrupted=interrupted))
        if s.is_sub_agent:
            if self._compact:
                cmds.extend(self._maybe_finish_sub_agent_batch(s))
            else:
                parent = self._sessions.get(s.parent_session_id or "")
                parent_session_id = parent.session_id if parent is not None and parent.is_sub_agent else None
                cmds.append(PrintBlankLine(session_id=parent_session_id))

        # Defensive: finalize any open streams so buffered markdown is flushed.
        if s.thinking_stream_active:
            s.reset_thinking()
            if not s.is_sub_agent:
                cmds.append(EndThinkingStream(session_id=e.session_id))
        if s.assistant_stream_active:
            s.assistant_stream_active = False
            cmds.append(EndAssistantStream(session_id=e.session_id))

        # Rare providers / edge cases may complete a step without emitting any
        # assistant deltas (or without the display consuming them). In that case,
        # fall back to rendering the final task result to avoid a "blank" step.
        if (
            not s.is_sub_agent
            and s.assistant_char_count == 0
            and e.task_result.strip()
            and not is_cancelled_task_result(e.task_result)
        ):
            cmds.append(StartAssistantStream(session_id=e.session_id))
            cmds.append(AppendAssistant(session_id=e.session_id, content=e.task_result))
            cmds.append(EndAssistantStream(session_id=e.session_id))

        if not s.is_sub_agent:
            cmds.append(TaskClockClear())
            self._spinner.clear_task_state()
            cmds.extend(self._spinner_stop_commands())
            cmds.append(StopTitleBlink())
            self._terminal_title_prefix = None if is_cancelled_task_result(e.task_result) else "✅"
            cmds.append(
                UpdateTerminalTitlePrefix(
                    prefix=self._terminal_title_prefix,
                    model_name=self._model_name,
                    session_title=self._session_title,
                )
            )
        elif self._any_task_active():
            cmds.extend(self._spinner_update_commands())
        else:
            cmds.extend(self._spinner_stop_commands())
        return cmds

    def _handle_InterruptEvent(self, e: events.InterruptEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = self._flush_pending_expanded_calls(e.session_id)
        self._spinner.clear_task_state()
        s.task_active = False
        s.terminal_status = "aborted"
        s.compacting = False
        s.pending_interactions.clear()
        s.clear_status_activity()
        cmds.extend(self._spinner_stop_commands())
        if s.is_sub_agent:
            content = s.finish_thinking()
            if content.strip():
                cmds.append(RenderSubAgentThinking(e.session_id, content))
        else:
            s.reset_thinking()
            self._terminal_title_prefix = None
        if not s.is_sub_agent:
            cmds.append(EndThinkingStream(session_id=e.session_id))
            cmds.append(EndAssistantStream(session_id=e.session_id))
        cmds.append(TaskClockClear())
        if not s.is_sub_agent:
            cmds.append(StopTitleBlink())
            cmds.append(
                UpdateTerminalTitlePrefix(
                    prefix=self._terminal_title_prefix,
                    model_name=self._model_name,
                    session_title=self._session_title,
                )
            )
        if e.show_notice and self._visible(e, s):
            cmds.append(RenderInterrupt(session_id=e.session_id))
        return cmds

    def _handle_ErrorEvent(self, e: events.ErrorEvent, *, s: _SessionState) -> list[RenderCommand]:
        cmds: list[RenderCommand] = []
        if not e.can_retry:
            cmds.extend(self._flush_pending_expanded_calls(e.session_id))
            s.task_active = False
            s.clear_status_activity()
            if s.is_sub_agent:
                content = s.finish_thinking()
                if content.strip():
                    cmds.append(RenderSubAgentThinking(e.session_id, content))
                s.task_finished_at = e.timestamp
                s.terminal_status = "error"
                s.task_result = e.error_message
                s.result_summary = c_sub_agent.extract_result_summary(e.error_message)
                cmds.extend(self._maybe_finish_sub_agent_batch(s))
        cmds.append(RenderError(e))
        if not e.can_retry:
            self._spinner.clear_task_state()
            if not self._any_task_active() and not self._side_question_pending:
                cmds.extend(self._spinner_stop_commands())
            if not s.is_sub_agent:
                cmds.append(TaskClockClear())
                cmds.append(StopTitleBlink())
                self._terminal_title_prefix = "❌"
                cmds.append(
                    UpdateTerminalTitlePrefix(
                        prefix=self._terminal_title_prefix,
                        model_name=self._model_name,
                        session_title=self._session_title,
                    )
                )
        cmds.extend(self._spinner_update_commands())
        return cmds

    def _handle_EndEvent(self, e: events.EndEvent, *, s: _SessionState) -> list[RenderCommand]:
        del e, s
        cmds: list[RenderCommand] = []
        self._spinner.reset()
        cmds.append(SpinnerStop())
        cmds.append(TaskClockClear())
        cmds.append(StopTitleBlink())
        self._terminal_title_prefix = None
        cmds.append(
            UpdateTerminalTitlePrefix(
                prefix=self._terminal_title_prefix,
                model_name=self._model_name,
                session_title=self._session_title,
            )
        )
        return cmds


# Event-type -> handler dispatch table, derived from the class's own `_handle_<EventName>` methods
# so a new handler needs no separate registration step.
_HANDLER_PREFIX = "_handle_"


def _build_event_handlers() -> dict[type[events.Event], Callable[..., list[RenderCommand]]]:
    """Map every `_handle_<EventName>` method (plus the shared notice handler) to its event class.

    Raises at import time when a handler has no matching `events.<EventName>` class, or when two
    handlers claim the same event, so a misnamed handler cannot silently never fire.
    """
    handlers: dict[type[events.Event], Callable[..., list[RenderCommand]]] = {
        event_cls: DisplayStateMachine._render_config_notice for event_cls in _NOTICE_EVENT_SPECS
    }
    for name, member in vars(DisplayStateMachine).items():
        if not name.startswith(_HANDLER_PREFIX) or not callable(member):
            continue
        event_name = name.removeprefix(_HANDLER_PREFIX)
        event_cls = getattr(events, event_name, None)
        if not isinstance(event_cls, type) or not issubclass(event_cls, events.Event):
            raise RuntimeError(f"DisplayStateMachine.{name} has no matching events.{event_name} event class")
        if event_cls in handlers:
            raise RuntimeError(f"duplicate DisplayStateMachine handler for events.{event_name}")
        handlers[event_cls] = member
    return handlers


DisplayStateMachine._EVENT_HANDLERS = _build_event_handlers()
