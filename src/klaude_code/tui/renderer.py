from __future__ import annotations

import asyncio
import contextlib
import io
import shutil
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, cast

from rich import box
from rich.console import Console, Group, RenderableType
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.segment import Segment
from rich.style import Style, StyleType
from rich.text import Text

from klaude_code.const import (
    MARKDOWN_LEFT_MARGIN,
    MARKDOWN_RIGHT_MARGIN,
    STATUS_DEFAULT_TEXT,
)
from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import events, tools
from klaude_code.protocol.background_task import ACTIVE_TASK_STATUSES, BackgroundTaskSnapshot, TaskResponse
from klaude_code.protocol.models import (
    AtFileImagesUIItem,
    BashUIExtra,
    ImageUIExtra,
    ReadPreviewUIExtra,
    SessionIdUIExtra,
    SubAgentState,
    UserImagesUIItem,
)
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
    PromptStatusLine,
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
    RenderTaskFileChangeSummary,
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
from klaude_code.tui.components import away_summary as c_away_summary
from klaude_code.tui.components import command_output as c_command_output
from klaude_code.tui.components import context_usage as c_context_usage
from klaude_code.tui.components import developer as c_developer
from klaude_code.tui.components import errors as c_errors
from klaude_code.tui.components import metadata as c_metadata
from klaude_code.tui.components import side_question as c_side_question
from klaude_code.tui.components import sub_agent as c_sub_agent
from klaude_code.tui.components import task_file_changes as c_task_file_changes
from klaude_code.tui.components import thinking as c_thinking
from klaude_code.tui.components import tools as c_tools
from klaude_code.tui.components import user_input as c_user_input
from klaude_code.tui.components import welcome as c_welcome
from klaude_code.tui.components.background_tasks import (
    TaskDirectory,
    parse_task_response,
    render_agent_launch,
    render_collaboration_call,
    render_sourced_message,
    render_task_control,
    render_task_outcome,
    task_label,
    unreported_finished_tasks,
)
from klaude_code.tui.components.common import format_more_lines_indicator, format_number, format_pascal_case
from klaude_code.tui.components.diffs import EXPAND_DIFFS_HINT, FOLD_DOC_PREVIEW_LINES
from klaude_code.tui.components.rich.clip import MaxLines
from klaude_code.tui.components.rich.markdown import MarkdownStream, NoInsetMarkdown, ThinkingMarkdown
from klaude_code.tui.components.rich.quote import Quote
from klaude_code.tui.components.rich.status import DynamicText, ResponsiveDynamicText, StackedStatusText
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme
from klaude_code.tui.components.tools import (
    AdaptiveIndent,
    ManageShellRow,
    parse_tool_arguments,
    render_shell_completion,
)
from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy, write_scrollback_bulk
from klaude_code.tui.input.pt_theme import CLASS_THINKING, CLASS_TOOL_RESULT
from klaude_code.tui.layout import (
    L0_CONTENT_INDENT,
    L0_CONTENT_PAD,
    L2_MARK_PAD,
    STATUS_SUB_AGENT_PREFIX,
    STATUS_SUB_AGENT_PREFIX_WIDTH,
)
from klaude_code.tui.status_runtime import clear_task_start, set_task_start
from klaude_code.tui.terminal import tty_state
from klaude_code.tui.terminal.image import print_kitty_image
from klaude_code.tui.terminal.notifier import (
    Notification,
    NotificationType,
    TerminalNotifier,
)
from klaude_code.tui.terminal.title import (
    is_title_blinking,
    start_terminal_title_blink,
    stop_terminal_title_blink,
    update_blink_params,
    update_terminal_title,
)
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail, is_visible

BASH_LIVE_TAIL_MAX_LINES = 5
TASK_NOTIFICATION_DELAY_S = 0.3
TASK_NOTIFICATION_TTY_POLL_S = 0.05
_SUB_AGENT_FILE_TOOLS = frozenset({tools.EDIT, tools.WRITE, tools.APPLY_PATCH})

# A fast-spewing command can deliver hundreds of output deltas per second;
# rendering the tail through Rich for each one wastes event-loop time. Cap
# tail repaints and flush trailing content once the interval elapses.
BASH_LIVE_TAIL_MIN_INTERVAL_S = 1 / 30

# Compact mode keeps reasoning out of the scrollback entirely, so the thinking
# stream is previewed in the prompt's live area instead: a short tail window
# that scrolls with the stream and collapses the moment thinking ends. Only the
# tail is ever visible, so the buffer keeps just enough trailing characters to
# fill the window — wrapping the whole reasoning text on every delta would grow
# with its length for no visible gain.
THINKING_LIVE_TAIL_MAX_LINES = 3
THINKING_LIVE_TAIL_BUFFER_CHARS = 1200
THINKING_LIVE_TAIL_MIN_INTERVAL_S = 1 / 20
THINKING_LIVE_TAIL_LEFT_PADDING = L0_CONTENT_INDENT

# Spinner updates are emitted per streamed LLM delta; rebuilding the Rich
# status snapshot for each one costs far more than the visible change (the
# status text only moves at sub-second granularity). Coalesce rebuilds to a
# fixed cadence and flush the trailing state once the interval elapses.
SPINNER_UPDATE_MIN_INTERVAL_S = 1 / 10

# Dedup key for the displayed spinner snapshot.
_SpinnerUpdateKey = tuple[object, object, object]
_REPLAY_CACHE_ENTRIES = 4096
_REPLAY_CACHE_CHARS = 4 * 1024 * 1024


def _text_fingerprint(text: Text) -> tuple[str, str, tuple[tuple[int, int, str], ...]]:
    """Content fingerprint of a Text: plain text, root style, and styled spans."""
    spans = tuple((span.start, span.end, str(span.style)) for span in text.spans)
    return (text.plain, str(text.style) if text.style else "", spans)


@dataclass
class _ActiveStream:
    session_id: str
    buffer: str
    mdstream: MarkdownStream
    rendered_text: str | None = None

    def append(self, content: str) -> None:
        self.buffer += content


class _StreamState:
    def __init__(self) -> None:
        self._active: _ActiveStream | None = None

    @property
    def is_active(self) -> bool:
        return self._active is not None

    @property
    def buffer(self) -> str:
        return self._active.buffer if self._active else ""

    @property
    def session_id(self) -> str | None:
        return self._active.session_id if self._active else None

    def start(self, session_id: str, mdstream: MarkdownStream) -> None:
        self._active = _ActiveStream(session_id=session_id, buffer="", mdstream=mdstream)

    def append(self, content: str) -> None:
        if self._active is None:
            return
        self._active.append(content)

    def render(self, *, transform: Callable[[str], str] | None = None, force: bool = False) -> None:
        active = self._active
        if active is None:
            return
        text = active.buffer
        if transform is not None:
            text = transform(text)
        if text == active.rendered_text or not text.strip():
            return
        stream = active.mdstream
        if force:
            stream.when = 0.0
        previous = stream.when
        stream.update(text)
        if stream.when != previous:
            active.rendered_text = text

    def finalize(self, paint: Callable[[MarkdownStream, str], None]) -> bool:
        if self._active is None:
            return False
        paint(self._active.mdstream, self._active.buffer)
        self._active = None
        return True


@dataclass(frozen=True, slots=True)
class _ReplayPaint:
    inputs: tuple[object, ...]
    ansi: str
    rendered: bool
    boundary: bool
    open_block: str | None
    last_print_key: tuple[str, ...] | None
    last_session_id: str | None
    size: int


@dataclass
class _SessionStatus:
    color: Style | None = None
    color_index: int | None = None
    sub_agent_state: SubAgentState | None = None
    parent_label: str | None = None
    rendered_assistant_replies: list[str] = field(default_factory=list)


# Inputs the system fills back in after a background call; they render as report rows.
_CALLBACK_SOURCES = frozenset({"shell_completion", "task_completion"})


class TUICommandRenderer:
    """Execute RenderCommand sequences and render them to the terminal.

    This is the only component that performs actual terminal rendering.
    """

    def __init__(
        self,
        theme: str | None = None,
        notifier: TerminalNotifier | None = None,
        status_sink: Callable[[tuple[PromptStatusLine, ...], str | None], None] | None = None,
        stream_sink: Callable[[tuple[str, ...], bool, str], None] | None = None,
        detail: TranscriptDetail | None = None,
        task_directory: TaskDirectory | None = None,
    ) -> None:
        self._theme_name = theme
        self.themes = get_theme(theme)
        self.console: Console = Console(theme=self.themes.app_theme)
        self.console.push_theme(self.themes.markdown_theme)

        self._stream_renderable: RenderableType | None = None
        self._prompt_frame_updates: list[Callable[[], None]] | None = None
        self._deferred_prompt_update_slots: dict[str, int] | None = None
        self._spinner_visible: bool = False
        self._prompt_status_active: bool = False
        self._main_task_status: str | None = None
        self._spinner_last_update_key: _SpinnerUpdateKey | None = None
        self._spinner_pending_update: SpinnerUpdate | None = None
        self._spinner_flush_handle: asyncio.TimerHandle | None = None
        self._spinner_last_apply_at: float = 0.0
        self._status_metadata_text: RenderableType | None = None
        self._status_separator_text: SeparatorText | None = None

        self._status_text: StackedStatusText = StackedStatusText(
            None,
            (Text(STATUS_DEFAULT_TEXT, style=ThemeKey.STATUS_TEXT),),
        )
        self._status_line_specs: tuple[SpinnerStatusLine, ...] = ()
        self._notifier = notifier
        self._notification_tasks: set[asyncio.Task[None]] = set()
        self._scrollback_boundary_printed = False
        self._status_sink = status_sink
        self._stream_sink = stream_sink
        self._assistant_stream = _StreamState()
        self._thinking_stream = _StreamState()

        # Replay renders Markdown at visible boundaries and skips intermediate UI.
        self._replay_mode: bool = False
        self._replay_paints: OrderedDict[tuple[object, ...], _ReplayPaint] = OrderedDict()
        self._replay_paint_chars = 0
        self._replay_event_index: int | None = None
        self._replay_geometry: tuple[object, ...] = ()

        self._bash_stream_active: bool = False
        self._bash_live_tail_lines: deque[str] = deque(maxlen=BASH_LIVE_TAIL_MAX_LINES)
        self._bash_live_partial_line: str = ""
        self._bash_live_hidden_lines: int = 0
        self._bash_live_last_render_at: float = 0.0
        self._bash_live_flush_handle: asyncio.TimerHandle | None = None

        self._thinking_live_active: bool = False
        self._thinking_live_buffer: str = ""
        self._thinking_preview_width = 0
        self._thinking_wrapped_lines: dict[str, tuple[str, ...]] = {}
        self._thinking_live_last_render_at: float = 0.0
        self._thinking_live_flush_handle: asyncio.TimerHandle | None = None

        self._sessions: dict[str, _SessionStatus] = {}
        self._shell_calls_with_identity: set[tuple[str, str]] = set()
        self._task_directory = task_directory if task_directory is not None else TaskDirectory()
        self._task_call_actions: dict[tuple[str, str], str] = {}
        # Compact mode reports a sub-agent's file changes once, in the block of the run that made them.
        self._sub_agent_changes: dict[str, list[events.ToolResultEvent]] = {}
        # What the last scrollback write was, when it can absorb a repeat:
        # Consecutive launches in one batch share a header; identical waits print once.
        self._last_print_key: tuple[str, ...] | None = None
        self._current_sub_agent_color: Style | None = None
        self._sub_agent_color_index = 0
        self._sub_agent_batch_color_starts: dict[str, int] = {}
        self._continuous_block_session_id: str | None = None
        self._last_printed_session_id: str | None = None
        self._detail = detail if detail is not None else TranscriptDetail()

    def set_theme(self, theme: str | None) -> None:
        """Swap palettes at runtime (terminal light/dark switch).

        Pushing the new app + markdown themes shadows every key of the
        previous pair on the console's theme stack; already-printed
        scrollback keeps its old colors until the next full repaint.
        """
        self._theme_name = theme
        self.themes = get_theme(theme)
        self.console.push_theme(self.themes.app_theme)
        self.console.push_theme(self.themes.markdown_theme)
        self.clear_replay_cache()

    def set_transcript_detail(self, detail: Detail) -> None:
        # The preview only exists in compact mode, and the rebuild that follows
        # a toggle re-derives it from the tape; drop the current one either way
        # so a switch mid-reasoning cannot strand it below the prompt.
        self._end_thinking_live_tail()
        self._detail.set(detail)

    @property
    def _compact(self) -> bool:
        return self._detail.is_compact

    def _visible(self, event: events.Event) -> bool:
        """Whether this event prints at the current detail level.

        A start event carries the identity even before the session is registered.
        """
        is_sub_agent = (
            event.sub_agent_state is not None
            if isinstance(event, events.TaskStartEvent)
            else self.is_sub_agent_session(event.session_id)
        )
        return is_visible(
            event,
            detail=self._detail.current,
            is_sub_agent=is_sub_agent,
        )

    def set_replay_mode(self, enabled: bool) -> None:
        """Enable or disable replay rendering mode.

        Replay mode is optimized for speed and stability:
        - Avoid Rich Live / bottom status rendering.
        - Coalesce markdown deltas until another session prints or the stream ends.
        """

        self._replay_mode = enabled

    def clear_replay_cache(self) -> None:
        self._replay_paints.clear()
        self._replay_paint_chars = 0

    async def execute_replay_event(self, commands: list[RenderCommand], index: int) -> None:
        self._replay_event_index = index
        try:
            await self.execute(commands)
        finally:
            self._replay_event_index = None

    def _replay_paint(self, part: str, draw: Callable[[], bool], *inputs: object) -> bool:
        buffer = self.console.file
        if self._replay_event_index is None or not isinstance(buffer, io.StringIO):
            return draw()

        key = (self._replay_event_index, part, *self._replay_geometry, self._detail.current, self._detail.folds_diffs)
        # The tape position is stable on append. Compare the current inputs as
        # well, since retractions, rewinds, and edited events can reuse a slot.
        inputs = (
            self._current_sub_agent_color,
            self._scrollback_boundary_printed,
            self._continuous_block_session_id,
            self._last_print_key,
            self._last_printed_session_id,
            *(value.model_dump_json() if isinstance(value, events.Event) else value for value in inputs),
        )
        cached = self._replay_paints.pop(key, None)
        if cached is not None:
            if cached.inputs == inputs:
                self._replay_paints[key] = cached
                buffer.write(cached.ansi)
                self._set_scrollback_boundary(cached.boundary)
                self._continuous_block_session_id = cached.open_block
                self._last_print_key = cached.last_print_key
                self._last_printed_session_id = cached.last_session_id
                return cached.rendered
            self._replay_paint_chars -= cached.size

        start = buffer.tell()
        rendered = draw()
        buffer.seek(start)
        ansi = buffer.read()
        size = len(ansi) + sum(len(value) for value in inputs if isinstance(value, str))
        # Rich assigns hyperlink IDs at render time, and local image previews
        # may reflect a file that changed since the previous pass.
        if (
            size <= _REPLAY_CACHE_CHARS // 64
            and "\x1b]8;" not in ansi
            and not any(isinstance(value, str) and "![" in value for value in inputs)
        ):
            self._replay_paints[key] = _ReplayPaint(
                inputs,
                ansi,
                rendered,
                self._scrollback_boundary_printed,
                self._continuous_block_session_id,
                self._last_print_key,
                self._last_printed_session_id,
                size,
            )
            self._replay_paint_chars += size
            while len(self._replay_paints) > _REPLAY_CACHE_ENTRIES or self._replay_paint_chars > _REPLAY_CACHE_CHARS:
                self._replay_paint_chars -= self._replay_paints.popitem(last=False)[1].size
        return rendered

    def reset_replay_state(self) -> None:
        self._sessions = {}
        self._main_task_status = None
        self._shell_calls_with_identity.clear()
        self._task_directory.reset()
        self._task_call_actions.clear()
        self._sub_agent_changes.clear()
        self._last_print_key = None
        self._last_printed_session_id = None
        self._set_scrollback_boundary(False)
        self._sub_agent_color_index = 0
        self._sub_agent_batch_color_starts = {}
        self._current_sub_agent_color = None
        self._assistant_stream = _StreamState()
        self._thinking_stream = _StreamState()
        self._cancel_thinking_live_flush()
        self._thinking_live_active = False
        self._thinking_live_buffer = ""
        self._clear_open_blocks()

    def flush_rebuild_tails(self) -> None:
        """Render open stream prefixes after a tape rebuild.

        A rebuild that happens mid-turn ends with streams that started but have
        not ended yet. Flush any remaining stable prefix before publishing the
        rebuild, leaving the streams open for upcoming live deltas.
        """
        self._flush_thinking(force=True)
        self._flush_assistant(force=True)
        if self._bash_stream_active:
            self._render_bash_live_tail()
        if self._thinking_live_active:
            self._render_thinking_live_tail()

    @contextmanager
    def bulk_render_capture(self) -> Iterator[io.StringIO]:
        """Render into memory instead of the terminal.

        Console output (including kitty image escapes, which also write to
        ``console.file``) accumulates in the returned buffer in order. The
        console size is pinned first: with an in-memory file Rich would fall
        back to environment-based size detection mid-capture. The caller
        flushes the buffer in a single scrollback write so the whole payload
        paints at once (see ``write_scrollback_bulk``).
        """

        console = self.console
        buffer = io.StringIO()
        size = console.size
        old_width, old_height = console._width, console._height  # pyright: ignore[reportPrivateUsage]
        old_force_terminal = console._force_terminal
        console._force_terminal = True if old_force_terminal is None else old_force_terminal
        old_file = console._file  # pyright: ignore[reportPrivateUsage]
        console.size = size
        console.file = buffer
        if self._replay_mode:
            self._replay_geometry = (
                size.width,
                size.height,
                self._theme_name,
                console.color_system,
                console.is_terminal,
                console.no_color,
            )
        try:
            yield buffer
        finally:
            console._force_terminal = old_force_terminal
            console._file = old_file  # pyright: ignore[reportPrivateUsage]
            console._width = old_width  # pyright: ignore[reportPrivateUsage]
            console._height = old_height  # pyright: ignore[reportPrivateUsage]

    # ---------------------------------------------------------------------
    # Session helpers
    # ---------------------------------------------------------------------

    def register_session(self, session_id: str, sub_agent_state: SubAgentState | None = None) -> None:
        st = self._sessions.setdefault(session_id, _SessionStatus())
        if sub_agent_state is None:
            return
        if st.sub_agent_state is not None:
            updates = {
                key: value
                for key, value in sub_agent_state.model_dump(exclude_unset=True, exclude_none=True).items()
                if value != ""
            }
            sub_agent_state = st.sub_agent_state.model_copy(update=updates)
        st.sub_agent_state = sub_agent_state
        self._task_directory.name_child(session_id, sub_agent_state.sub_agent_type, sub_agent_state.sub_agent_desc)
        if st.color_index is None:
            batch_id = sub_agent_state.parent_tool_batch_id
            batch_index = sub_agent_state.parent_tool_batch_index
            batch_size = sub_agent_state.parent_tool_batch_size
            color_index = self._get_sub_agent_batch_color_index(batch_id, batch_index, batch_size)
            if color_index is not None:
                color = self.themes.sub_agent_styles[color_index]
            else:
                color, color_index = self._pick_sub_agent_color()
            st.color = color
            st.color_index = color_index

    def _register_background_agent(self, session_id: str, task: BackgroundTaskSnapshot) -> None:
        known = self._sessions.get(session_id)
        self.register_session(
            session_id,
            SubAgentState(
                sub_agent_type=task.agent_type
                or (known.sub_agent_state.sub_agent_type if known and known.sub_agent_state else "agent"),
                sub_agent_desc=task.description,
                sub_agent_prompt="",
                parent_tool_batch_id=task.parent_tool_batch_id,
                parent_tool_batch_index=task.parent_tool_batch_index,
                parent_tool_batch_size=task.parent_tool_batch_size,
            ),
        )

    def _get_sub_agent_batch_color_index(
        self, batch_id: str | None, batch_index: int | None, batch_size: int | None
    ) -> int | None:
        palette_size = len(self.themes.sub_agent_styles)
        if batch_id is None or batch_index is None or not palette_size:
            return None
        batch_color_start = self._sub_agent_batch_color_starts.get(batch_id)
        if batch_color_start is None:
            batch_color_start = self._sub_agent_color_index
            self._sub_agent_batch_color_starts[batch_id] = batch_color_start
            reserved_colors = max(batch_size or 0, batch_index + 1)
            self._sub_agent_color_index = (batch_color_start + reserved_colors) % palette_size
        return (batch_color_start + batch_index + 1) % palette_size

    def is_sub_agent_session(self, session_id: str) -> bool:
        return session_id in self._sessions and self._sessions[session_id].sub_agent_state is not None

    def _advance_sub_agent_color_index(self) -> None:
        palette_size = len(self.themes.sub_agent_styles)
        if palette_size == 0:
            self._sub_agent_color_index = 0
            return
        self._sub_agent_color_index = (self._sub_agent_color_index + 1) % palette_size

    def _pick_sub_agent_color(self) -> tuple[Style, int]:
        self._advance_sub_agent_color_index()
        palette = self.themes.sub_agent_styles
        if not palette:
            return Style(), 0
        return palette[self._sub_agent_color_index], self._sub_agent_color_index

    def _get_session_sub_agent_color(self, session_id: str) -> Style:
        st = self._sessions.get(session_id)
        if st and st.color:
            return st.color
        return Style()

    @contextmanager
    def session_print_context(self, session_id: str) -> Iterator[None]:
        """Temporarily switch to sub-agent quote style."""

        st = self._sessions.get(session_id)
        if st is not None and st.color:
            self._current_sub_agent_color = st.color
        try:
            yield
        finally:
            self._current_sub_agent_color = None

    # ---------------------------------------------------------------------
    # Low-level printing & bottom status
    # ---------------------------------------------------------------------

    def _share_quote_indent(self, content: RenderableType) -> RenderableType:
        """Let the child gutter occupy the content's existing left margin."""
        indent = c_tools.TOOL_GROUP_INDENT
        if isinstance(content, ManageShellRow):
            return self._share_quote_indent(content.render_for_width(self.console.width))
        if isinstance(content, Group):
            return Group(*(self._share_quote_indent(item) for item in content.renderables))
        if isinstance(content, Padding):
            return Padding(
                content.renderable,
                (content.top, content.right, content.bottom, max(0, content.left - indent)),
                style=content.style,
                expand=content.expand,
            )
        if isinstance(content, AdaptiveIndent):
            return AdaptiveIndent(content.renderable, content.indent, shared_indent=indent)
        return content

    def print(
        self,
        *objects: Any,
        style: StyleType | None = None,
        end: str = "\n",
        overflow: Literal["fold", "crop", "ellipsis", "ignore"] = "ellipsis",
    ) -> None:
        self._last_print_key = None
        if self._current_sub_agent_color:
            if objects:
                self._set_scrollback_boundary(False)
                content = self._share_quote_indent(objects[0] if len(objects) == 1 else Group(*objects))
                self.console.print(
                    Quote(content, style=Style(color=self._current_sub_agent_color.color), prefix="▌ "),
                    overflow=overflow,
                )
            elif not self._scrollback_boundary_printed:
                self._set_scrollback_boundary(True)
                self.console.print(
                    Quote(Text(""), style=Style(color=self._current_sub_agent_color.color), prefix="▌ "),
                    overflow="ellipsis",
                )
            else:
                return
            return
        if not objects and self._scrollback_boundary_printed:
            return
        self._set_scrollback_boundary(not objects)
        self.console.print(*objects, style=style, end=end, overflow=overflow)

    def _set_scrollback_boundary(self, printed: bool) -> None:
        if self._scrollback_boundary_printed == printed:
            return
        self._scrollback_boundary_printed = printed

    def _clear_open_blocks(self) -> None:
        self._continuous_block_session_id = None

    def _render_sub_agent_switch_header(self, session_id: str) -> RenderableType | None:
        st = self._sessions.get(session_id)
        if st is None or st.sub_agent_state is None:
            return None
        state = st.sub_agent_state
        color = self._get_session_sub_agent_color(session_id)
        fg = Style(color=color.color) if color.color is not None else Style()
        title = format_pascal_case(state.sub_agent_type or "agent")
        desc = " ".join(state.sub_agent_desc.split())
        header = Text(no_wrap=True, overflow="ellipsis")
        header.append(title, style=fg + Style(bold=True))
        if desc:
            header.append(f"  {desc}", style=fg + Style(italic=True))
        return header

    def _prepare_session_block(
        self,
        session_id: str,
        *,
        show_sub_agent_header: bool = True,
        separate_same_session: bool = False,
    ) -> None:
        """Isolate blocks across different sessions (and between full-mode tool blocks)."""
        if self._compact or not session_id:
            return
        previous = self._last_printed_session_id
        if previous is not None and previous != session_id:
            if self._continuous_block_session_id is not None:
                self._flush_open_blocks(scoped=False)
            else:
                # When transitioning away from a sub-agent block that ended with a quoted
                # gutter blank line, still emit one unquoted top-level separator line.
                if self.is_sub_agent_session(previous):
                    self._set_scrollback_boundary(False)
                self._print_blank_line(None)
            header = (
                self._render_sub_agent_switch_header(session_id)
                if show_sub_agent_header and self.is_sub_agent_session(session_id)
                else None
            )
            if header is not None:
                with self.session_print_context(session_id):
                    self.print(header)
        elif separate_same_session and previous == session_id:
            self._print_blank_line(session_id)

    def _open_continuous_block(self, session_id: str) -> None:
        self._continuous_block_session_id = session_id

    def _print_blank_line(self, session_id: str | None = None) -> None:
        if session_id is not None and self.is_sub_agent_session(session_id):
            with self.session_print_context(session_id):
                self.print()
        else:
            self.print()

    def _flush_open_blocks(self, *, scoped: bool = True) -> None:
        if self._continuous_block_session_id is None:
            return
        session_id = self._continuous_block_session_id
        self._print_blank_line(session_id if scoped else None)
        self._clear_open_blocks()

    def flush_open_blocks(self, *, scoped: bool = True) -> None:
        self._flush_open_blocks(scoped=scoped)

    def _flush_open_blocks_before(self, cmd: RenderCommand) -> None:
        if self._continuous_block_session_id is None:
            return

        # Invisible lifecycle events must not split an otherwise continuous
        # tool block. TaskStart has not registered its session yet.
        event = getattr(cmd, "event", None)
        if isinstance(event, events.Event) and not self._visible(event):
            return

        match cmd:
            case PrintBlankLine():
                self._clear_open_blocks()
                return
            case (
                MainTaskStatus()
                | BackgroundTasksStatus()
                | SpinnerStart()
                | SpinnerStop()
                | SpinnerUpdate()
                | TaskClockStart()
                | TaskClockClear()
            ):
                return
            case UpdateTerminalTitlePrefix() | StartTitleBlink() | StopTitleBlink():
                return
            case (
                RenderToolCall()
                | RenderToolResult()
                | RenderToolBlock()
                | RenderCompactToolResult()
                | RenderBashCommandStart()
                | AppendBashCommandOutput()
                | RenderBashCommandEnd()
            ):
                if isinstance(cmd, RenderToolBlock):
                    next_sid = cmd.call_event.session_id
                    if next_sid != self._continuous_block_session_id:
                        self._flush_open_blocks(scoped=False)
                return
            case RenderDeveloperMessage():
                return
            case RenderError(event=event) if event.can_retry:
                return
            case RenderUserMessage(event=event) if event.source == "peer_message":
                return
            case RenderUserMessage(event=event) if self._compact and event.source in _CALLBACK_SOURCES:
                # A background report is not a new turn: it joins the tool block it answers.
                return
            case (
                StartThinkingStream()
                | AppendThinking()
                | EndThinkingStream()
                | StartAssistantStream()
                | AppendAssistant()
                | EndAssistantStream()
            ):
                # Stream lifecycle events need not produce visible text. Commit
                # the separator only when Markdown writes its first stable chunk.
                return
            case _:
                # A gutter-only separator belongs inside one child's output,
                # never between sessions or before a top-level summary.
                next_session_id = getattr(event, "session_id", getattr(cmd, "session_id", None))
                self._flush_open_blocks(scoped=next_session_id == self._continuous_block_session_id)

    def spinner_start(self) -> None:
        self._spinner_visible = True
        if not self._flush_pending_spinner_update():
            self._emit_prompt_status()

    def spinner_stop(self) -> None:
        self._flush_pending_spinner_update()
        self._spinner_visible = False
        self._status_separator_text = None
        self._emit_prompt_status(self._prompt_metadata_lines(), None)

    def spinner_update(
        self,
        metadata_text: RenderableType | None = None,
        status_lines: tuple[SpinnerStatusLine, ...] = (),
        separator_text: SeparatorText | None = None,
    ) -> None:
        update = SpinnerUpdate(
            right_text=metadata_text,
            status_lines=status_lines,
            separator_text=separator_text,
        )
        # Inside the throttle window the payload is stashed as-is; the
        # (comparatively expensive) content key is only materialized when an
        # update is actually applied.
        if time.monotonic() - self._spinner_last_apply_at < SPINNER_UPDATE_MIN_INTERVAL_S:
            self._spinner_pending_update = update
            self._schedule_spinner_flush()
            return
        self._cancel_spinner_flush()
        self._spinner_pending_update = None
        self._apply_spinner_update(update)

    def _spinner_update_key(self, update: SpinnerUpdate) -> _SpinnerUpdateKey:
        return (
            self._spinner_right_text_key(update.right_text),
            tuple(
                (
                    line.session_id,
                    line.sub_agent_continuation,
                    line.sub_agent_animated,
                    line.continuation_leading,
                    line.continuation_mark,
                    line.waiting,
                    self._spinner_text_key(line.text),
                )
                for line in update.status_lines
            ),
            update.separator_text,
        )

    def _apply_spinner_update(self, update: SpinnerUpdate) -> bool:
        """Apply a spinner update unless its rendered content is unchanged.

        Returns True when a new status snapshot was emitted.
        """
        new_key = self._spinner_update_key(update)
        if new_key == self._spinner_last_update_key:
            return False
        self._spinner_last_update_key = new_key
        self._spinner_last_apply_at = time.monotonic()
        self._status_metadata_text = update.right_text
        self._status_separator_text = update.separator_text
        self._status_line_specs = update.status_lines

        rendered_status_lines = tuple(self._render_status_line(line) for line in update.status_lines)

        self._status_text = StackedStatusText(
            metadata_text=update.right_text,
            status_lines=rendered_status_lines,
        )
        self._emit_prompt_status()
        return True

    def _schedule_spinner_flush(self) -> None:
        if self._spinner_flush_handle is not None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (synchronous callers, e.g. tests): apply now so
            # behavior matches the un-throttled contract.
            self._flush_pending_spinner_update()
            return
        due = self._spinner_last_apply_at + SPINNER_UPDATE_MIN_INTERVAL_S
        self._spinner_flush_handle = loop.call_later(max(0.0, due - time.monotonic()), self._flush_spinner_update)

    def _flush_spinner_update(self) -> None:
        self._spinner_flush_handle = None
        self._flush_pending_spinner_update()

    def _flush_pending_spinner_update(self) -> bool:
        """Apply any pending update now, cancelling a scheduled flush.

        Returns True when a new status snapshot was emitted.
        """
        self._cancel_spinner_flush()
        pending = self._spinner_pending_update
        if pending is None:
            return False
        self._spinner_pending_update = None
        return self._apply_spinner_update(pending)

    def _cancel_spinner_flush(self) -> None:
        handle = self._spinner_flush_handle
        if handle is None:
            return
        self._spinner_flush_handle = None
        with contextlib.suppress(Exception):
            handle.cancel()

    def set_prompt_status_active(self, active: bool) -> None:
        self._prompt_status_active = active
        if not active:
            self._cancel_spinner_flush()
            self._spinner_pending_update = None
            self._emit_prompt_status((), None)
            self._emit_prompt_stream((), end_of_stream=True)
            return
        self._flush_pending_spinner_update()
        self._emit_prompt_status()

    def _emit_prompt_status(
        self,
        lines: tuple[PromptStatusLine, ...] | None = None,
        separator_text: SeparatorText | None = None,
    ) -> None:
        if self._status_sink is None:
            return
        if lines is None:
            lines = self._prompt_status_lines()
            separator_text = self._status_separator_text
        # Prompt-toolkit owns status in both running and idle states; the
        # background-task footer always closes the block.
        if self._main_task_status is not None:
            lines = (*lines, PromptStatusLine(self._main_task_status, show_spinner=False))
        resolved_separator_text = self._resolve_separator_text(separator_text)
        sink = self._status_sink
        self._publish_prompt_update(lambda: sink(lines, resolved_separator_text), channel="status")

    @staticmethod
    def _resolve_separator_text(separator_text: SeparatorText | None) -> str | None:
        if separator_text is None:
            return None
        if isinstance(separator_text, DynamicSeparatorText):
            return separator_text.render()
        return separator_text

    def refresh_prompt_status(self) -> None:
        if self._prompt_status_active and not self._flush_pending_spinner_update():
            self._emit_prompt_status()

    def _prompt_status_lines(self) -> tuple[PromptStatusLine, ...]:
        if not (self._prompt_status_active and self._spinner_visible):
            return ()
        rendered = self.console.render_lines(self._status_text, self.console.options, pad=False)
        lines = tuple("".join(segment.text for segment in line if not segment.control).rstrip() for line in rendered)
        nonempty_lines = [line for line in lines if line]
        if not nonempty_lines:
            return ()
        result: list[PromptStatusLine] = []
        status_index = 0
        for line, rendered_line in zip(lines, rendered, strict=True):
            if not line:
                continue
            fragments = self._prompt_status_fragments(rendered_line)
            inline_spinner = False
            show_spinner = True
            refresh_elapsed = False
            spec = self._status_line_specs[status_index] if status_index < len(self._status_line_specs) else None
            if spec is not None:
                status_index += 1
                if spec.sub_agent_continuation:
                    show_spinner = False
                elif spec.session_id is not None and self.is_sub_agent_session(spec.session_id):
                    show_spinner = False
                    refresh_elapsed = spec.sub_agent_animated and not self._compact
                    if self._compact and spec.sub_agent_animated and fragments:
                        inline_spinner = True
                        fragments = self._strip_prompt_fragment_prefix(fragments, STATUS_SUB_AGENT_PREFIX_WIDTH)
            result.append(
                PromptStatusLine(
                    line,
                    "status",
                    fragments,
                    show_spinner,
                    inline_spinner,
                    waiting=spec.waiting if spec is not None else False,
                    refresh_elapsed=refresh_elapsed,
                )
            )
        if self._status_metadata_text is not None:
            result[-1] = replace(result[-1], kind="metadata")
        return tuple(result)

    @staticmethod
    def _prompt_status_fragments(segments: list[Segment]) -> tuple[tuple[str, str], ...]:
        fragments: list[tuple[str, str]] = []
        for segment in segments:
            if segment.control or not segment.text:
                continue
            style = segment.style
            attrs: list[str] = []
            if style is not None:
                if style.color is not None:
                    triplet = style.color.get_truecolor()
                    attrs.append(f"fg:#{triplet.red:02x}{triplet.green:02x}{triplet.blue:02x}")
                if style.bgcolor is not None:
                    triplet = style.bgcolor.get_truecolor()
                    attrs.append(f"bg:#{triplet.red:02x}{triplet.green:02x}{triplet.blue:02x}")
                for enabled, name in (
                    (style.bold, "bold"),
                    (style.italic, "italic"),
                    (style.underline, "underline"),
                    (style.reverse, "reverse"),
                ):
                    if enabled:
                        attrs.append(name)
            fragments.append((" ".join(attrs) or "class:meta", segment.text))
        while fragments and fragments[-1][1].endswith(" "):
            style, text = fragments[-1]
            stripped = text.rstrip()
            if stripped:
                fragments[-1] = (style, stripped)
                break
            fragments.pop()
        return tuple(fragments)

    @staticmethod
    def _strip_prompt_fragment_prefix(
        fragments: tuple[tuple[str, str], ...], prefix_length: int
    ) -> tuple[tuple[str, str], ...]:
        remaining = prefix_length
        stripped: list[tuple[str, str]] = []
        for style, text in fragments:
            if remaining >= len(text):
                remaining -= len(text)
                continue
            if remaining:
                text = text[remaining:]
                remaining = 0
            if text:
                stripped.append((style, text))
        return tuple(stripped)

    def _prompt_metadata_lines(self) -> tuple[PromptStatusLine, ...]:
        if self._status_metadata_text is None:
            return ()
        rendered = self.console.render_lines(self._status_metadata_text, self.console.options, pad=False)
        lines = tuple("".join(segment.text for segment in line if not segment.control).rstrip() for line in rendered)
        return tuple(PromptStatusLine(line, "metadata") for line in lines if line)

    def _emit_prompt_stream(
        self,
        lines: tuple[str, ...] | None = None,
        *,
        end_of_stream: bool = False,
        style_class: str = CLASS_TOOL_RESULT,
    ) -> None:
        if self._stream_sink is None:
            return
        sink = self._stream_sink
        self._publish_prompt_update(lambda: sink(lines or (), end_of_stream, style_class), channel="stream")

    def _prompt_stream_lines(self, renderable: RenderableType, *, no_wrap: bool = False) -> tuple[str, ...]:
        options = self.console.options
        if no_wrap:
            options = options.update(no_wrap=True, overflow="ellipsis")
        rendered = self.console.render_lines(renderable, options, pad=False)
        lines = tuple("".join(segment.text for segment in line if not segment.control).rstrip() for line in rendered)
        return tuple(line for line in lines if line)

    def _render_status_line(self, line: SpinnerStatusLine) -> RenderableType:
        text = line.text
        session_id = line.session_id
        if session_id is None or not self.is_sub_agent_session(session_id):
            return text

        color = self._get_session_sub_agent_color(session_id)
        fg_only = Style(color=color.color)

        if not self._compact:

            def _render_expanded() -> Text:
                if isinstance(text, DynamicText):
                    content = text.snapshot()
                elif isinstance(text, Text):
                    content = text.copy()
                else:
                    content = Text(str(text))
                if content.plain:
                    content.stylize(fg_only, 0, len(content))
                return content

            return DynamicText(_render_expanded) if isinstance(text, DynamicText) else _render_expanded()

        def _render() -> Text:
            if isinstance(text, DynamicText):
                content = text.snapshot()
            elif isinstance(text, Text):
                content = text.copy()
            else:
                content = Text(str(text))
            if line.sub_agent_continuation:
                for span in tuple(content.spans):
                    if span.style == ThemeKey.TOOL_NAME and span.start > 0:
                        content.stylize(Style(bold=False), span.start, span.end)
                if line.continuation_leading:
                    marker = (
                        f"{line.continuation_mark} "
                        if line.continuation_mark
                        else c_sub_agent.COMPACT_CONTINUATION_PREFIX
                    )
                else:
                    marker = c_sub_agent.COMPACT_CONTINUATION_INDENT
                prefix_text = f"{L2_MARK_PAD}{marker}"
            else:
                prefix_text = STATUS_SUB_AGENT_PREFIX
            prefix = Text(prefix_text, style=fg_only)
            rendered = Text.assemble(prefix, content)
            if not line.sub_agent_continuation:
                boundaries = [
                    index for marker in (" · ", " ✓", " ✗", " cancelled") if (index := content.plain.find(marker)) >= 0
                ]
                identity_end = min(boundaries, default=len(content))
                rendered.stylize(fg_only, 0, len(prefix) + identity_end)
            return rendered

        return DynamicText(_render) if isinstance(text, DynamicText) else _render()

    @staticmethod
    def _spinner_text_key(text: RenderableType) -> object:
        if isinstance(text, DynamicText):
            return ("DynamicText", *_text_fingerprint(text.snapshot()))
        if isinstance(text, Text):
            return ("Text", *_text_fingerprint(text))
        if isinstance(text, str):
            return ("str", text)
        return ("other", id(text))

    @staticmethod
    def _spinner_right_text_key(text: RenderableType | None) -> object:
        if text is None:
            return ("none",)
        if isinstance(text, ResponsiveDynamicText):
            # The narrow variant derives from the same state, so fingerprinting
            # the full render is enough to detect content changes.
            return ("ResponsiveDynamicText", *_text_fingerprint(text.render(narrow=False)))
        if isinstance(text, Text):
            return ("Text", *_text_fingerprint(text))
        if isinstance(text, str):
            return ("str", text)
        if isinstance(text, DynamicText):
            return ("DynamicText", *_text_fingerprint(text.snapshot()))
        # Fall back to a unique key so we never skip updates for unknown renderables.
        return ("other", object())

    def set_stream_renderable(
        self,
        renderable: RenderableType | None,
        *,
        style_class: str = CLASS_TOOL_RESULT,
        max_lines: int | None = None,
        no_wrap: bool = False,
    ) -> None:
        if renderable is None:
            self._stream_renderable = None
            self._emit_prompt_stream((), end_of_stream=True)
            return

        self._stream_renderable = renderable
        lines = self._prompt_stream_lines(renderable, no_wrap=no_wrap)
        if max_lines is not None:
            lines = lines[-max_lines:]
        self._emit_prompt_stream(lines, style_class=style_class)

    # ---------------------------------------------------------------------
    # Stream helpers (MarkdownStream)
    # ---------------------------------------------------------------------

    def _new_thinking_mdstream(self) -> MarkdownStream:
        return MarkdownStream(
            mdargs={
                "code_theme": self.themes.code_theme,
                "style": ThemeKey.THINKING,
            },
            theme=self.themes.thinking_markdown_theme,
            console=self.console,
            live_sink=None,
            mark=c_thinking.THINKING_MARK,
            mark_style=ThemeKey.THINKING,
            left_margin=MARKDOWN_LEFT_MARGIN,
            right_margin=MARKDOWN_RIGHT_MARGIN,
            markdown_class=ThinkingMarkdown,
            scrollback_write_sink=self._mark_scrollback_content,
        )

    def _new_assistant_mdstream(self) -> MarkdownStream:
        live_sink = None if self._replay_mode else self.set_stream_renderable
        return MarkdownStream(
            mdargs={"code_theme": self.themes.code_theme},
            theme=self.themes.markdown_theme,
            console=self.console,
            live_sink=live_sink,
            mark="●",
            left_margin=MARKDOWN_LEFT_MARGIN,
            right_margin=MARKDOWN_RIGHT_MARGIN,
            image_callback=self.display_image,
            scrollback_write_sink=self._mark_scrollback_content,
        )

    def _mark_scrollback_content(self) -> None:
        # Both Markdown streams are owned by the main session.
        self._flush_open_blocks(scoped=False)
        owner = self._assistant_stream.session_id or self._thinking_stream.session_id
        if not self._compact and owner and self._last_printed_session_id not in (None, owner):
            self._print_blank_line(None)
        if owner:
            self._last_printed_session_id = owner
        self._set_scrollback_boundary(False)

    def _flush_thinking(self, *, force: bool = False) -> None:
        self._thinking_stream.render(transform=c_thinking.normalize_thinking_content, force=force)

    def _flush_assistant(self, *, force: bool = False) -> None:
        self._assistant_stream.render(force=force)

    def _flush_streams_before_interleaved_output(self, cmd: RenderCommand) -> None:
        owner = self._assistant_stream.session_id or self._thinking_stream.session_id
        if owner is None:
            return
        match cmd:
            case (
                MainTaskStatus()
                | StartThinkingStream()
                | AppendThinking()
                | EndThinkingStream()
                | StartAssistantStream()
                | AppendAssistant()
                | EndAssistantStream()
                | BackgroundTasksStatus()
                | AppendBashCommandOutput()
                | SpinnerStart()
                | SpinnerStop()
                | SpinnerUpdate()
                | PrintBlankLine()
                | TaskClockStart()
                | TaskClockClear()
                | UpdateTerminalTitlePrefix()
                | StartTitleBlink()
                | StopTitleBlink()
            ):
                return
            case RenderDeveloperMessage(event=event) if not c_developer.need_render_developer_message(event):
                return
            case RenderToolResult(is_sub_agent_session=True) if self._compact:
                return
            case RenderTimeMarker() | RenderSubAgentBatchSummary():
                pass
            case (
                RenderSubAgentResponse()
                | RenderSubAgentThinking()
                | RenderInterrupt()
                | RenderCompactionSummary()
                | RenderHandoff()
                | RenderForkSummary()
                | RenderForkCacheHitRate()
                | RenderRewind()
                | RenderTurnTiming()
            ):
                pass
            case RenderToolBlock():
                pass
            case _:
                event = getattr(cmd, "event", None)
                if isinstance(event, events.Event) and not self._visible(event):
                    return

        self._flush_thinking(force=True)
        self._flush_assistant(force=True)

    def _paint_final_markdown(self, stream: MarkdownStream, text: str, *, thinking: bool = False) -> None:
        if thinking:
            text = c_thinking.normalize_thinking_content(text)

        def draw() -> bool:
            stream.update(text, final=True)
            return True

        # Cached finals are standalone. An interleaved prefix already changed
        # what this stream's final write should contain.
        if stream.when or "![" in text:
            draw()
        else:
            self._replay_paint("thinking" if thinking else "assistant", draw, text)

    # ---------------------------------------------------------------------
    # Event-specific rendering helpers
    # ---------------------------------------------------------------------

    def _print_keyed(self, renderable: RenderableType, key: tuple[str, ...]) -> None:
        self.print(renderable)
        self._last_print_key = key

    def _print_if_present(self, renderable: RenderableType | None) -> bool:
        if renderable is None:
            return False
        self.print(renderable)
        return True

    def display_tool_call(self, e: events.ToolCallEvent, *, shell_task: ShellTaskSnapshot | None = None) -> bool:
        is_agent_launch = c_tools.is_sub_agent_tool(e.tool_name)
        color_index = (
            self._get_sub_agent_batch_color_index(e.tool_batch_id, e.tool_batch_index, e.tool_batch_size)
            if is_agent_launch
            else None
        )
        if not self._visible(e):
            return False
        if is_agent_launch:
            key = ("agent-launch", e.session_id, e.tool_batch_id or e.tool_call_id)
            color = self.themes.sub_agent_styles[color_index] if color_index is not None else None
            self._print_keyed(
                render_agent_launch(
                    e.arguments,
                    first=self._last_print_key != key,
                    multiple=(e.tool_batch_size or 1) > 1,
                    color=color,
                ),
                key,
            )
            return True
        if e.tool_name == tools.MANAGE_TASKS:
            args = parse_tool_arguments(e.arguments)
            action = str(args.get("action", ""))
            self._task_call_actions[(e.session_id, e.tool_call_id)] = action
            if action == "wait":
                key = ("task-wait", e.session_id, str(args.get("task_id") or ""))
                if self._last_print_key == key:
                    return True
                self._print_keyed(
                    render_collaboration_call(
                        e.tool_name, e.arguments, self._task_directory, detail=self._detail.current
                    ),
                    key,
                )
                return True
        if e.tool_name == tools.MESSAGE_PEER:
            # The body is the message itself, so its length follows the detail level.
            self.print(
                render_collaboration_call(e.tool_name, e.arguments, self._task_directory, detail=self._detail.current)
            )
            return True
        if e.tool_name not in {tools.MANAGE_TASKS, tools.MANAGE_SHELL, tools.LIST_PEERS}:
            return self._replay_paint(
                "tool-call", lambda: self._print_if_present(c_tools.render_tool_call(e, detail=self._detail.current)), e
            )
        renderable = c_tools.render_tool_call(
            e, shell_task=shell_task, task_directory=self._task_directory, detail=self._detail.current
        )
        if renderable is not None:
            self.print(renderable)
            if (
                e.tool_name == tools.MANAGE_SHELL
                and shell_task is not None
                and (shell_task.description.strip() or shell_task.command.strip())
            ):
                self._shell_calls_with_identity.add((e.session_id, e.tool_call_id))
            return True
        return False

    def display_tool_call_result(self, e: events.ToolResultEvent, *, is_sub_agent: bool = False) -> bool:
        if not self._visible(e):
            return False
        shell_call_key = (e.session_id, e.tool_call_id)
        show_shell_task_identity = shell_call_key not in self._shell_calls_with_identity
        self._shell_calls_with_identity.discard(shell_call_key)
        if self._compact and is_sub_agent:
            if e.tool_name in _SUB_AGENT_FILE_TOOLS and not e.is_error:
                # Interleaved with the main agent's rows these read as noise; the
                # run's block summarizes them (and shows the diffs under ctrl-t).
                self._sub_agent_changes.setdefault(e.session_id, []).append(e)
            return False
        task_action = self._task_call_actions.pop((e.session_id, e.tool_call_id), "")
        if e.tool_name == tools.MANAGE_TASKS and self._compact and task_action != "list" and e.status == "success":
            response = parse_task_response(e.result, e.ui_extra)
            if response is not None:
                return self.display_task_outcomes(response)
        if c_tools.is_sub_agent_tool(e.tool_name):
            # A launched child reports through its own block; only a launch that
            # never produced a child has nowhere else to show its error.
            if not e.is_error or isinstance(e.ui_extra, SessionIdUIExtra):
                return False
            self.print(
                AdaptiveIndent(
                    c_errors.render_tool_error(e.result, style=ThemeKey.ERROR, detail=self._detail.current),
                    c_tools.TOOL_SUBJECT_INDENT,
                )
            )
            return True

        if (
            self._compact
            and not is_sub_agent
            and e.tool_name == tools.READ
            and isinstance(e.ui_extra, ReadPreviewUIExtra)
        ):
            return False

        # Fetched page content is bulky and the tool call line already shows the
        # URL, so drop the body in compact transcript mode (same as Read).
        if self._compact and not is_sub_agent and e.tool_name == tools.WEB_FETCH and not e.is_error:
            return False

        if is_sub_agent and e.is_error:
            style = ThemeKey.INTERRUPT if e.status == "aborted" else ThemeKey.ERROR
            self.print(
                AdaptiveIndent(
                    c_errors.render_tool_error(
                        e.result,
                        style=style,
                        detail=self._detail.current,
                        max_lines=c_tools.SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES,
                    ),
                    c_tools.TOOL_SUBJECT_INDENT,
                )
            )
            return True

        if not is_sub_agent and isinstance(e.ui_extra, ImageUIExtra):
            self.display_image(e.ui_extra.file_path)

        max_lines = c_tools.SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES if is_sub_agent else c_tools.FULL_TOOL_RESULT_MAX_LINES

        def draw() -> bool:
            return self._print_if_present(
                c_tools.render_tool_result(
                    e,
                    code_theme=self.themes.code_theme,
                    detail=self._detail.current,
                    max_lines=max_lines,
                    show_shell_task_identity=show_shell_task_identity,
                    task_action=task_action,
                    task_directory=self._task_directory,
                    fold_diffs=self._detail.folds_diffs,
                )
            )

        if e.tool_name in {tools.MANAGE_TASKS, tools.MANAGE_SHELL, tools.LIST_PEERS, tools.MESSAGE_PEER}:
            return draw()
        return self._replay_paint("tool-result", draw, e, is_sub_agent)

    def display_tool_block(self, cmd: RenderToolBlock) -> bool:
        """Render a paired tool call + result as one atomic, rail-bound block in expanded mode."""
        call_ev = cmd.call_event
        res_ev = cmd.result_event
        session_id = call_ev.session_id
        is_sub_agent = cmd.is_sub_agent_session
        call_visible = self._visible(call_ev)
        result_visible = self._visible(res_ev)
        if not call_visible and not result_visible:
            return False

        status_shell_task: ShellTaskSnapshot | None = None
        inline_shell_status = False
        inline_task: BackgroundTaskSnapshot | None = None
        skip_single_task_header = False
        task_action = ""

        if call_ev.tool_name == tools.MANAGE_SHELL and res_ev.status == "success":
            shell_ui = c_tools.extract_shell_task_ui_extra(res_ev.ui_extra, res_ev.result)
            if shell_ui is not None:
                for task in shell_ui.tasks:
                    if task.status not in ACTIVE_TASK_STATUSES:
                        self._task_directory.claim_task(task.task_id)
                if shell_ui.action != "list" and len(shell_ui.tasks) == 1:
                    status_shell_task = shell_ui.tasks[0]
                    inline_shell_status = True
        elif call_ev.tool_name == tools.MANAGE_TASKS:
            task_action = str(parse_tool_arguments(call_ev.arguments).get("action", ""))
            if res_ev.status == "success":
                response = parse_task_response(res_ev.result, res_ev.ui_extra)
                if response is not None:
                    self._task_directory.update(response.tasks)
                    for task in response.tasks:
                        if task.status not in ACTIVE_TASK_STATUSES:
                            self._task_directory.claim_report(task)
                    if task_action != "list" and len(response.tasks) == 1:
                        inline_task = response.tasks[0]
                        skip_single_task_header = True

        header = (
            c_tools.render_tool_call(
                call_ev,
                shell_task=cmd.shell_task,
                status_shell_task=status_shell_task,
                inline_task=inline_task,
                task_directory=self._task_directory,
                detail=self._detail.current,
            )
            if call_visible
            else None
        )

        body: RenderableType | None = None
        if result_visible:
            max_lines = (
                c_tools.SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES if is_sub_agent else c_tools.FULL_TOOL_RESULT_MAX_LINES
            )
            if is_sub_agent and res_ev.is_error:
                style = ThemeKey.INTERRUPT if res_ev.status == "aborted" else ThemeKey.ERROR
                rail_style = ThemeKey.INTERRUPT if res_ev.status == "aborted" else ThemeKey.ERROR_DIM
                body = c_tools.render_result_rail(
                    c_errors.render_tool_error(
                        res_ev.result,
                        style=style,
                        detail=self._detail.current,
                        max_lines=max_lines,
                    ),
                    indent=c_tools.TOOL_SUBJECT_INDENT,
                    style=rail_style,
                )
            else:
                body = c_tools.render_tool_result(
                    res_ev,
                    code_theme=self.themes.code_theme,
                    detail=self._detail.current,
                    max_lines=max_lines,
                    show_shell_task_identity=False,
                    inline_shell_status=inline_shell_status,
                    skip_single_task_header=skip_single_task_header,
                    rail=True,
                    task_action=task_action,
                    task_directory=self._task_directory,
                    fold_diffs=self._detail.folds_diffs,
                )

        parts = [part for part in (header, body) if part is not None]
        if not parts:
            if not is_sub_agent and isinstance(res_ev.ui_extra, ImageUIExtra):
                self._prepare_session_block(session_id)
                self.display_image(res_ev.ui_extra.file_path)
                self._last_printed_session_id = session_id
                return True
            return False

        self._prepare_session_block(session_id, separate_same_session=True)
        block: RenderableType = parts[0] if len(parts) == 1 else Group(*parts)
        with self.session_print_context(session_id):
            self.print(block)
            if not is_sub_agent and isinstance(res_ev.ui_extra, ImageUIExtra):
                self.display_image(res_ev.ui_extra.file_path)
        self._last_printed_session_id = session_id
        self._open_continuous_block(session_id)
        return True

    def display_compact_tool_result(self, event: events.ToolResultEvent, arguments: str) -> None:
        exit_code = event.ui_extra.exit_code if isinstance(event.ui_extra, BashUIExtra) else None
        self._replay_paint(
            "compact-tool-result",
            lambda: self._print_if_present(
                c_tools.render_compact_tool_result(
                    event.tool_name, arguments, event.result, status=event.status, exit_code=exit_code
                )
            ),
            event,
            arguments,
        )

    def display_developer_message(self, e: events.DeveloperMessageEvent) -> bool:
        if not self._visible(e):
            return False
        if not c_developer.need_render_developer_message(e):
            return False
        with self.session_print_context(e.session_id):
            self.print(c_developer.render_developer_message(e))

            if e.item.ui_extra:
                for ui_item in e.item.ui_extra.items:
                    if isinstance(ui_item, (AtFileImagesUIItem, UserImagesUIItem)):
                        for image_path in ui_item.paths:
                            self.display_image(image_path)
        return True

    def display_notice(self, e: events.NoticeEvent) -> None:
        if not self._visible(e):
            return
        with self.session_print_context(e.session_id):
            self.print(c_command_output.render_notice(e))
            self.print()

    def display_away_summary(self, e: events.AwaySummaryEvent) -> None:
        if not self._visible(e):
            return
        with self.session_print_context(e.session_id):
            self.print(c_away_summary.render_away_summary(e))
            self.print()

    def display_side_question(self, e: events.SideQuestionEvent) -> None:
        """Print a `/btw` answer as a self-contained panel in the scrollback.

        The panel is written to scrollback rather than a prompt-owned overlay so
        the answer keeps terminal scrolling, selection, and link handling, and so
        transcript rebuilds and history replay reproduce it like any other block.
        """
        if not self._visible(e):
            return
        terminal_width = shutil.get_terminal_size().columns
        panel_width = min(100, terminal_width) - MARKDOWN_LEFT_MARGIN
        with self.session_print_context(e.session_id):
            self.console.push_theme(self.themes.markdown_theme)
            panel = c_side_question.render_side_question(
                e,
                code_theme=self.themes.code_theme,
                width=panel_width,
            )
            self.print(Padding(panel, (0, 0, 0, MARKDOWN_LEFT_MARGIN)), overflow="fold")
            self.console.pop_theme()
            self.print()

    def display_session_stats(self, e: events.SessionStatsEvent) -> None:
        if not self._visible(e):
            return
        with self.session_print_context(e.session_id):
            self.print(c_command_output.render_session_stats(e))
            self.print()

    def display_context_usage(self, e: events.ContextUsageEvent) -> None:
        if not self._visible(e):
            return
        with self.session_print_context(e.session_id):
            self.print(c_context_usage.render_context_usage(e))
            self.print()

    def display_bash_command_start(self, e: events.BashCommandStartEvent) -> None:
        # The user input line already shows `!cmd`; bash output is streamed as it arrives.
        # We keep minimal rendering here to avoid adding noise.
        del e
        self._cancel_bash_live_flush()
        self._bash_stream_active = True
        self._bash_live_tail_lines.clear()
        self._bash_live_partial_line = ""
        self._bash_live_hidden_lines = 0

    def _append_bash_live_tail(self, content: str) -> None:
        merged = self._bash_live_partial_line + content
        if not merged:
            return

        parts = merged.splitlines(keepends=True)
        if parts and not parts[-1].endswith(("\n", "\r")):
            self._bash_live_partial_line = parts[-1]
            complete = parts[:-1]
        else:
            self._bash_live_partial_line = ""
            complete = parts

        for part in complete:
            if len(self._bash_live_tail_lines) == self._bash_live_tail_lines.maxlen:
                self._bash_live_hidden_lines += 1
            self._bash_live_tail_lines.append(part.rstrip("\r\n"))

    def _schedule_bash_live_tail_render(self) -> None:
        if self._bash_live_flush_handle is not None:
            return
        now = time.monotonic()
        due = self._bash_live_last_render_at + BASH_LIVE_TAIL_MIN_INTERVAL_S
        if now >= due:
            self._render_bash_live_tail()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._render_bash_live_tail()
            return
        self._bash_live_flush_handle = loop.call_later(due - now, self._flush_bash_live_tail)

    def _flush_bash_live_tail(self) -> None:
        self._bash_live_flush_handle = None
        if self._bash_stream_active:
            self._render_bash_live_tail()

    def _cancel_bash_live_flush(self) -> None:
        handle = self._bash_live_flush_handle
        if handle is None:
            return
        self._bash_live_flush_handle = None
        with contextlib.suppress(Exception):
            handle.cancel()

    def _render_bash_live_tail(self) -> None:
        self._bash_live_last_render_at = time.monotonic()
        lines = list(self._bash_live_tail_lines)
        if self._bash_live_partial_line:
            lines.append(self._bash_live_partial_line)

        rendered = Text(style=ThemeKey.TOOL_RESULT)
        if self._bash_live_hidden_lines > 0:
            rendered.append(
                format_more_lines_indicator(self._bash_live_hidden_lines),
                style=ThemeKey.TOOL_RESULT_TRUNCATED,
            )
            if lines:
                rendered.append("\n")

        rendered.append("\n".join(lines))
        self.set_stream_renderable(
            c_tools.indent_bash_output(rendered),
            no_wrap=True,
        )

    def display_bash_command_delta(self, e: events.BashCommandOutputDeltaEvent) -> None:
        if not self._bash_stream_active:
            self._bash_stream_active = True
            self._bash_live_tail_lines.clear()
            self._bash_live_partial_line = ""
            self._bash_live_hidden_lines = 0

        content = e.content
        if content == "":
            return

        self._append_bash_live_tail(content)
        self._schedule_bash_live_tail_render()

    def display_bash_command_end(self, e: events.BashCommandEndEvent) -> None:
        del e
        self._cancel_bash_live_flush()
        if self._bash_stream_active:
            self.set_stream_renderable(None)
        self._bash_stream_active = False
        self._bash_live_tail_lines.clear()
        self._bash_live_partial_line = ""
        self._bash_live_hidden_lines = 0

    # ---------------------------------------------------------------------
    # Thinking preview (compact mode)
    # ---------------------------------------------------------------------

    def _start_thinking_live_tail(self) -> None:
        self._cancel_thinking_live_flush()
        self._thinking_live_active = True
        self._thinking_live_buffer = ""
        self._thinking_wrapped_lines.clear()

    def _append_thinking_live_tail(self, content: str) -> None:
        if not self._thinking_live_active or not content:
            return
        self._thinking_live_buffer = (self._thinking_live_buffer + content)[-THINKING_LIVE_TAIL_BUFFER_CHARS:]
        self._schedule_thinking_live_tail_render()

    def _end_thinking_live_tail(self) -> None:
        self._cancel_thinking_live_flush()
        was_active = self._thinking_live_active
        self._thinking_live_active = False
        self._thinking_live_buffer = ""
        if was_active:
            self.set_stream_renderable(None)

    def _schedule_thinking_live_tail_render(self) -> None:
        # A rebuild replays every delta at once; it only needs the final tail,
        # which `flush_rebuild_tails` renders when the replay is done.
        if self._replay_mode or self._thinking_live_flush_handle is not None:
            return
        now = time.monotonic()
        due = self._thinking_live_last_render_at + THINKING_LIVE_TAIL_MIN_INTERVAL_S
        if now >= due:
            self._render_thinking_live_tail()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._render_thinking_live_tail()
            return
        self._thinking_live_flush_handle = loop.call_later(due - now, self._flush_thinking_live_tail)

    def _flush_thinking_live_tail(self) -> None:
        self._thinking_live_flush_handle = None
        if self._thinking_live_active:
            self._render_thinking_live_tail()

    def _cancel_thinking_live_flush(self) -> None:
        handle = self._thinking_live_flush_handle
        if handle is None:
            return
        self._thinking_live_flush_handle = None
        with contextlib.suppress(Exception):
            handle.cancel()

    def _render_thinking_live_tail(self) -> None:
        self._thinking_live_last_render_at = time.monotonic()
        width = self.console.width
        if width != self._thinking_preview_width:
            self._thinking_wrapped_lines.clear()
            self._thinking_preview_width = width

        # The window only shows the last few physical rows. Wrap backwards and
        # retain the visible source lines for the next frame.
        wrapped: dict[str, tuple[str, ...]] = {}
        rows: list[str] = []
        for source_line in reversed(self._thinking_live_buffer.splitlines()):
            text = " ".join(source_line.split())
            if not text:
                continue
            lines = self._thinking_wrapped_lines.get(text)
            if lines is None:
                lines = self._prompt_stream_lines(
                    c_tools.AdaptiveIndent(Text(text, overflow="fold"), THINKING_LIVE_TAIL_LEFT_PADDING)
                )
            wrapped[text] = lines
            rows.extend(reversed(lines))
            if len(rows) >= THINKING_LIVE_TAIL_MAX_LINES:
                break
        self._thinking_wrapped_lines = wrapped
        if wrapped:
            visible = tuple(reversed(rows[:THINKING_LIVE_TAIL_MAX_LINES]))
            self._stream_renderable = Text("\n".join(visible), no_wrap=True)
            self._emit_prompt_stream(visible, style_class=CLASS_THINKING)

    def display_welcome(self, event: events.WelcomeEvent) -> None:
        self._task_directory.name_main(event.session_id)
        welcome = c_welcome.render_welcome(event, detail=self._detail.current)
        if welcome is not None:
            self.print(welcome)

    def display_welcome_context(self, event: events.WelcomeContextEvent) -> None:
        context = c_welcome.render_welcome_context(event, detail=self._detail.current)
        if context is not None:
            self.print(context)

    def display_task_outcomes(self, response: TaskResponse, *, include_shells: bool = True) -> bool:
        """Report newly finished tasks once, in their compact transcript shape.

        A finished agent normally prints through its `▌` batch block; when that
        block never printed (history replay without snapshots), the report or
        wait result that carries the result builds the same block instead.
        """
        self._task_directory.update(response.tasks)
        finished = unreported_finished_tasks(response, self._task_directory)
        if not include_shells:
            # A child's finished bash tasks stay in the child's own transcript;
            # the parent transcript reports the child run, not each shell it ran.
            finished = [task for task in finished if task.ref.kind != "shell"]
        summaries: list[SubAgentSummary] = []
        fallback_changes: dict[str, list[c_tools.FileChangeStat]] = {}
        for task in finished:
            if task.ref.kind != "agent":
                continue
            metadata = task.result.metadata if task.result is not None else None
            text = (task.result.text or task.result.summary or "") if task.result is not None else ""
            text = text or (response.output if len(response.tasks) == 1 else "")
            session_id = task.ref.session_id or f"task:{task.ref.task_id}"
            if task.result is not None and task.result.file_changes:
                fallback_changes[session_id] = [
                    c_tools.FileChangeStat(path=change.path, added=change.added, removed=change.removed)
                    for change in task.result.file_changes
                ]
            known = self._sessions.get(session_id)
            agent_type = task.agent_type or (
                known.sub_agent_state.sub_agent_type
                if known is not None and known.sub_agent_state is not None
                else "agent"
            )
            self._register_background_agent(session_id, task)
            summaries.append(
                SubAgentSummary(
                    session_id=session_id,
                    title=format_pascal_case(agent_type),
                    description=task.description,
                    status="success"
                    if task.status == "completed"
                    else "aborted"
                    if task.status == "stopped"
                    else "error",
                    model_id=metadata.model_name if metadata is not None else None,
                    model_label=metadata.model_label if metadata is not None else None,
                    duration_s=task.ended_at - task.started_at if task.ended_at is not None else None,
                    tool_count=0,
                    token_count=c_sub_agent.sub_agent_token_count(metadata),
                    result_summary=c_sub_agent.extract_result_summary(text) if text.strip() else task.status,
                )
            )
        shells = [render_task_outcome(task) for task in finished if task.ref.kind == "shell"]
        if shells:
            # Report rows join the open tool block, like the calls they answer.
            self.print(Group(*shells))
        if summaries:
            self._flush_open_blocks(scoped=False)
            if shells:
                self.print()
            self._render_sub_agent_summaries(tuple(summaries), fallback_changes)
            return False
        return bool(shells)

    def display_user_message(self, event: events.UserMessageEvent) -> bool:
        """Print a user turn or a sourced input; True when it continues the open tool block."""
        if not self._visible(event):
            return False
        if event.source == "task_completion" and self._compact:
            response = event.task_response or parse_task_response(event.content)
            if response is not None:
                return self.display_task_outcomes(
                    response, include_shells=not self.is_sub_agent_session(event.session_id)
                )
        if event.source in {"peer_message", "task_completion"}:
            sourced = render_sourced_message(
                event,
                detail=self._detail.current,
                directory=self._task_directory,
                drop_shell_tasks=event.source == "task_completion" and self.is_sub_agent_session(event.session_id),
            )
            if sourced is None:
                return False
            if self.is_sub_agent_session(event.session_id):
                # A sourced message addressed to a child is child content: it
                # must keep the child's gutter, never read as a parent-level row.
                self._prepare_session_block(event.session_id)
                with self.session_print_context(event.session_id):
                    self.print(sourced)
            else:
                self._prepare_session_block(event.session_id)
                self.print(sourced)
            self._last_printed_session_id = event.session_id
            if event.source == "peer_message":
                return True
        elif event.source == "shell_completion":
            tasks = event.shell_tasks
            if tasks:
                tasks = [task for task in tasks if self._task_directory.claim_task(task.task_id)]
                if not tasks:
                    # A wait or an earlier report already printed this finish.
                    return self._compact
            self._prepare_session_block(event.session_id)
            self.print(render_shell_completion(tasks, detail=self._detail.current))
            self._last_printed_session_id = event.session_id
            if self._compact:
                return True
        else:
            self._prepare_session_block(event.session_id)
            if "/" in event.content:
                self.print(c_user_input.render_user_input(event.content))
            else:
                self._replay_paint(
                    "user", lambda: self._print_if_present(c_user_input.render_user_input(event.content)), event.content
                )
            self._last_printed_session_id = event.session_id
        self.print()
        return False

    def display_time_marker(self, label: str) -> None:
        self.print(Text(f"⏱ {label}", style=ThemeKey.TIME_MARKER))
        self.print()

    def display_task_start(self, event: events.TaskStartEvent) -> None:
        # Registration owns the session's color slot and must happen at every
        # detail level -- `_visible` also depends on it.
        self.register_session(event.session_id, event.sub_agent_state)
        if event.sub_agent_state is None or not self._visible(event):
            return
        session = self._sessions[event.session_id]
        session.rendered_assistant_replies.clear()
        parent = self._sessions.get(event.parent_session_id or "")
        parent_state = parent.sub_agent_state if parent is not None else None
        session.parent_label = (
            " ".join(parent_state.sub_agent_desc.split()) or format_pascal_case(parent_state.sub_agent_type)
            if parent_state is not None
            else None
        )
        self._prepare_session_block(event.session_id, show_sub_agent_header=False)
        with self.session_print_context(event.session_id):
            self.print(
                c_sub_agent.render_sub_agent_call(
                    event.sub_agent_state,
                    self._get_session_sub_agent_color(event.session_id),
                    code_theme=self.themes.code_theme,
                    effective_model=event.model_id,
                    effective_effort=event.effort,
                    parent_label=session.parent_label,
                )
            )
        self._last_printed_session_id = event.session_id
        self._print_blank_line(event.session_id)

    def display_image(self, file_path: str, caption: str | None = None) -> None:
        self._set_scrollback_boundary(False)
        if caption:
            caption_style = self.console.get_style("markdown.image.placeholder", default="dim")
            caption_text = caption_style.render(
                f"\n↓ {caption}",
                color_system=cast(Any, self.console.color_system),
            )
            print(caption_text, file=self.console.file, flush=True)
        path = Path(file_path)
        if not path.exists():
            self.print(
                c_tools.AdaptiveIndent(
                    Text(f"Image not found: {path}", style=ThemeKey.TOOL_RESULT, overflow="ellipsis", no_wrap=True),
                    c_tools.TOOL_SUBJECT_INDENT,
                )
            )
            return
        print_kitty_image(file_path, file=self.console.file)

    def display_task_metadata(self, event: events.TaskMetadataEvent) -> None:
        if not self._visible(event):
            return
        task = self._task_directory.task(event.metadata.background_task_id)
        renderable = c_metadata.render_task_metadata(
            event,
            detail=self._detail.current,
            background_task_description=task_label(task) if task is not None else None,
        )
        if renderable is None:
            return
        self.print(renderable)
        self.print()

    def display_turn_timing(self, label: str, duration_s: float) -> None:
        """Print the compact-view one-line turn timing above the metadata block."""
        hours, remainder = divmod(max(0, int(duration_s)), 3600)
        minutes, seconds = divmod(remainder, 60)
        duration = " ".join(f"{value}{unit}" for value, unit in ((hours, "h"), (minutes, "m"), (seconds, "s")) if value)
        line = Text(f"  Worked for {duration or '0s'}", style=ThemeKey.METADATA)
        line.append(f" · {label}", style=ThemeKey.METADATA_DIM)
        self.print(line)

    def display_task_file_change_summary(self, event: events.TaskFileChangeSummaryEvent) -> None:
        if not self._visible(event):
            return
        self.print(c_task_file_changes.render_task_file_change_summary(event))
        self.print()

    @staticmethod
    def _unprinted_sub_agent_result(session: _SessionStatus, task_result: str) -> str:
        """Return only the part of task_result not already rendered via RenderSubAgentResponse."""
        normalized = task_result.strip()
        if not normalized or not session.rendered_assistant_replies:
            return task_result

        def _compact_ws(text: str) -> str:
            return " ".join(text.split())

        normalized_ws = _compact_ws(normalized)
        replies = session.rendered_assistant_replies
        for start in range(len(replies)):
            suffix = replies[start:]
            raw_joined = "".join(suffix)
            if raw_joined.strip() == normalized or _compact_ws(raw_joined) == normalized_ws:
                return ""
            spaced_joined = " ".join(part.strip() for part in suffix if part.strip())
            if _compact_ws(spaced_joined) == normalized_ws:
                return ""
            # Handle length continuation where early segments printed and only a tail remains.
            stripped_prefix = raw_joined.strip()
            if stripped_prefix and normalized.startswith(stripped_prefix):
                return normalized[len(stripped_prefix) :].lstrip()
            if spaced_joined and normalized.startswith(spaced_joined):
                return normalized[len(spaced_joined) :].lstrip()
        return task_result

    def display_task_finish(self, event: events.TaskFinishEvent, *, interrupted: bool = False) -> None:
        if not self._visible(event):
            return
        session = self._sessions[event.session_id]
        cancelled = events.is_cancelled_task_result(event.task_result)
        if interrupted or cancelled:
            remaining = "" if cancelled else self._unprinted_sub_agent_result(session, event.task_result)
            self._print_sub_agent_finish(event.session_id, status="interrupted", result=remaining)
            return
        remaining = self._unprinted_sub_agent_result(session, event.task_result)
        self._print_sub_agent_finish(event.session_id, status="done", result=remaining)
        if event.task_result.strip():
            self._task_directory.record_quoted_result(event.session_id)

    def _print_sub_agent_finish(
        self, session_id: str, *, status: Literal["done", "error", "interrupted"], result: str = ""
    ) -> None:
        session = self._sessions[session_id]
        if session.sub_agent_state is not None:
            with self.session_print_context(session_id):
                self.print(
                    c_sub_agent.render_sub_agent_result(
                        session.sub_agent_state,
                        result,
                        status=status,
                        color=session.color,
                        code_theme=self.themes.code_theme,
                        parent_label=session.parent_label,
                    )
                )

    def display_sub_agent_batch_summary(self, summaries: tuple[SubAgentSummary, ...]) -> None:
        summaries = tuple(summary for summary in summaries if self._task_directory.claim_summary(summary.session_id))
        self._render_sub_agent_summaries(summaries)

    def _sub_agent_change_view(
        self, session_id: str, fallback: list[c_tools.FileChangeStat] | None = None
    ) -> RenderableType | None:
        """The files a finished run changed: per-file stats, plus each diff under ctrl-t."""
        results = self._sub_agent_changes.pop(session_id, [])
        stats = [stat for result in results for stat in c_tools.file_change_stats(result)] or (fallback or [])
        if not stats:
            return None
        totals: dict[str, list[int]] = {}
        for stat in stats:
            counts = totals.setdefault(stat.path, [0, 0])
            counts[0] += stat.added
            counts[1] += stat.removed
        changes = c_sub_agent.render_sub_agent_changes(
            [c_tools.FileChangeStat(path=path, added=counts[0], removed=counts[1]) for path, counts in totals.items()]
        )
        if self._detail.folds_diffs:
            return changes
        diffs = [
            # Align with the changes block, not the gutter.
            Padding(diff, (0, 0, 0, len(c_sub_agent.COMPACT_CONTINUATION_INDENT)))
            for result in results
            if (diff := c_tools.render_compact_file_change(result, code_theme=self.themes.code_theme, fold=False))
        ]
        return Group(changes, *diffs)

    def _render_sub_agent_summaries(
        self,
        summaries: tuple[SubAgentSummary, ...],
        fallback_changes: dict[str, list[c_tools.FileChangeStat]] | None = None,
    ) -> None:
        rendered: list[RenderableType] = []
        for summary in summaries:
            session_id = summary.session_id
            color = self._get_session_sub_agent_color(session_id)
            content = c_sub_agent.render_compact_sub_agent_summary(
                title=summary.title,
                description=summary.description,
                status=summary.status,
                model_id=summary.model_label or summary.model_id,
                effort=summary.effort,
                duration_s=summary.duration_s,
                tool_count=summary.tool_count,
                token_count=summary.token_count,
                result_summary=summary.result_summary,
                color=color,
                changes=self._sub_agent_change_view(session_id, (fallback_changes or {}).get(session_id)),
            )
            rendered.append(
                Padding(
                    Quote(
                        content,
                        style=Style(color=color.color),
                        prefix="▌ ",
                    ),
                    0,
                    style=Style(bgcolor=color.bgcolor),
                    expand=True,
                )
            )
        if summaries:
            self.print(Group(*rendered))
            self.print()

    def display_interrupt(self, session_id: str | None = None) -> None:
        with self.session_print_context(session_id or ""):
            self.print(c_user_input.render_interrupt())
            self.print()

    def display_error(self, event: events.ErrorEvent) -> None:
        if not self._visible(event):
            return
        message = event.compact_message if self._compact and event.compact_message else event.error_message
        content = c_errors.render_error(Text(message), can_retry=event.can_retry)
        if event.can_retry:
            content = c_tools.AdaptiveIndent(content, c_tools.TOOL_GROUP_INDENT)
        if event.session_id:
            with self.session_print_context(event.session_id):
                self.print(content)
        else:
            self.print(content)
        if not event.can_retry:
            if self.is_sub_agent_session(event.session_id):
                self._print_sub_agent_finish(event.session_id, status="error")
            self.print()

    @staticmethod
    def _strip_summary_tags(text: str) -> str:
        """Remove XML-ish wrapper tags from compaction/handoff summaries."""
        return (
            text.replace("<summary>", "")
            .replace("</summary>", "")
            .replace("<read_files>", "")
            .replace("</read_files>", "")
            .replace("<modified-files>", "")
            .replace("</modified-files>", "")
        )

    def display_compaction_summary(
        self,
        summary: str,
        kept_items_brief: tuple[tuple[str, int, str], ...] = (),
        *,
        session_id: str | None = None,
    ) -> None:
        # A child's compaction is child content; the gutter keeps it from
        # reading as a parent-level block.
        with self.session_print_context(session_id or ""):
            self._print_compaction_summary(summary, kept_items_brief)

    def _print_compaction_summary(self, summary: str, kept_items_brief: tuple[tuple[str, int, str], ...]) -> None:
        stripped = self._strip_summary_tags(summary).strip()
        if not stripped:
            return
        self.print()
        self.print(Text("※ Context Compacted", style=ThemeKey.COMPACTION_SUMMARY))
        content: RenderableType = NoInsetMarkdown(
            stripped, code_theme=self.themes.code_theme, style=ThemeKey.COMPACTION_SUMMARY
        )
        if self._detail.folds_diffs:
            content = MaxLines(
                content,
                FOLD_DOC_PREVIEW_LINES,
                ellipsis_style=ThemeKey.COMPACTION_SUMMARY,
                expand_hint=EXPAND_DIFFS_HINT,
            )
        with self.console.use_theme(self.themes.markdown_theme):
            self.print(Quote(content, prefix=L0_CONTENT_PAD, style=Style()))

        tool_counts: dict[str, int] = {}
        for item_type, count, _ in kept_items_brief:
            if item_type not in ("User", "Assistant"):
                tool_counts[item_type] = tool_counts.get(item_type, 0) + count
        if tool_counts:
            parts = [f"{tool} x {count}" if count > 1 else tool for tool, count in tool_counts.items()]
            line = Text(f"Kept uncompacted: {', '.join(parts)}", style=ThemeKey.COMPACTION_SUMMARY)
            self.print(Quote(line, prefix=L0_CONTENT_PAD, style=Style()))

        self.print()

    def display_fork_cache_hit_rate(
        self,
        *,
        fork_label: str,
        cache_read_tokens: int,
        cache_creation_tokens: int,
        input_tokens: int,
        cache_hit_rate: float,
        fallback_used: bool,
    ) -> None:
        line = Text()
        line.append(f"  {fork_label} cache: ", style=ThemeKey.METADATA_DIM)
        if fallback_used:
            line.append("not shared (different model)", style=ThemeKey.METADATA_DIM)
        else:
            total = cache_read_tokens + cache_creation_tokens + input_tokens
            hit_pct = round(cache_hit_rate * 100)
            line.append(f"{hit_pct}% hit ", style=ThemeKey.METADATA)
            line.append(
                f"({format_number(cache_read_tokens)} reused / {format_number(total)} total)",
                style=ThemeKey.METADATA_DIM,
            )
        self.print(line)
        self.print()

    def display_fork_summary(
        self,
        *,
        summary: str,
        source_message_count: int,
        tokens_before: int | None,
        cache_hit_rate: float | None,
    ) -> None:
        """Render the `/rewind` summary panel (ForkSummaryEntry)."""
        self.print(
            Rule(
                Text("Rewind Summary", style=ThemeKey.REWIND),
                characters="=",
                style=ThemeKey.LINES,
            )
        )
        self.print()

        meta_parts: list[str] = []
        if source_message_count:
            plural = "messages" if source_message_count != 1 else "message"
            meta_parts.append(f"Summarized {source_message_count} {plural}")
        if tokens_before is not None:
            meta_parts.append(f"~{format_number(tokens_before)} tokens")
        if meta_parts:
            self.print(Text("  " + " · ".join(meta_parts), style=ThemeKey.REWIND_INFO))
            self.print()

        terminal_width = shutil.get_terminal_size().columns
        panel_width = min(100, terminal_width) - MARKDOWN_LEFT_MARGIN
        self.console.push_theme(self.themes.markdown_theme)
        panel = Panel(
            NoInsetMarkdown(summary, code_theme=self.themes.code_theme, style=ThemeKey.REWIND_NOTE),
            box=box.SIMPLE,
            border_style=ThemeKey.LINES,
            style=ThemeKey.REWIND_NOTE,
            width=panel_width,
        )
        self.print(Padding(panel, (0, 0, 0, MARKDOWN_LEFT_MARGIN)))
        self.console.pop_theme()

        if cache_hit_rate is not None:
            self.print(Text(f"  cache hit {round(cache_hit_rate * 100)}%", style=ThemeKey.METADATA_DIM))
            self.print()

    def display_handoff(self, summary: str, *, session_id: str | None = None) -> None:
        with self.session_print_context(session_id or ""):
            self._print_handoff(summary)

    def _print_handoff(self, summary: str) -> None:
        self.print(
            Rule(
                Text("Context Handed Off", style=ThemeKey.HANDOFF),
                characters="=",
                style=ThemeKey.LINES,
            )
        )
        self.print()

        stripped = self._strip_summary_tags(summary.strip())

        terminal_width = shutil.get_terminal_size().columns
        panel_width = min(100, terminal_width) - 2

        self.console.push_theme(self.themes.markdown_theme)
        panel = Panel(
            NoInsetMarkdown(stripped, code_theme=self.themes.code_theme, style=ThemeKey.HANDOFF_NOTE),
            box=box.SIMPLE,
            border_style=ThemeKey.LINES,
            style=ThemeKey.COMPACTION_SUMMARY_PANEL,
            width=panel_width,
        )
        self.print(Padding(panel, (0, 0, 0, MARKDOWN_LEFT_MARGIN)))
        self.console.pop_theme()
        self.print()

    def display_rewind(
        self,
        # Legacy: RewindEntry is no longer written; kept so old sessions replay.
        checkpoint_id: int,
        note: str,
        rationale: str,
        original_user_message: str,
        messages_discarded: int | None,
    ) -> None:
        self.print(
            Rule(
                Text(f"Rewound to Checkpoint {checkpoint_id}", style=ThemeKey.REWIND),
                characters="=",
                style=ThemeKey.LINES,
            )
        )
        self.print()

        if messages_discarded:
            self.print(Text(f"  Discarded {messages_discarded} messages", style=ThemeKey.REWIND_INFO))

        if rationale:
            self.print(Text("  Rationale:", style=ThemeKey.REWIND_INFO))
            rationale_preview = rationale[:300] + "..." if len(rationale) > 300 else rationale
            self.print(
                Padding(
                    Panel(
                        NoInsetMarkdown(
                            rationale_preview, code_theme=self.themes.code_theme, style=ThemeKey.REWIND_NOTE
                        ),
                        box=box.SIMPLE,
                        border_style=ThemeKey.LINES,
                        style=ThemeKey.REWIND_NOTE,
                    ),
                    (0, 0, 0, 4),
                )
            )

        if original_user_message:
            self.print(Text("  Returned to:", style=ThemeKey.REWIND_INFO))
            msg_preview = (
                original_user_message[:200] + "..." if len(original_user_message) > 200 else original_user_message
            )
            self.print(
                Padding(
                    Panel(
                        Text(msg_preview, style=ThemeKey.REWIND_USER_MESSAGE),
                        box=box.SIMPLE,
                        border_style=ThemeKey.LINES,
                    ),
                    (0, 0, 0, 4),
                )
            )

        self.print(Text("  Summary:", style=ThemeKey.REWIND_INFO))
        note_preview = note[:300] + "..." if len(note) > 300 else note
        self.print(
            Padding(
                Panel(
                    NoInsetMarkdown(note_preview, code_theme=self.themes.code_theme, style=ThemeKey.REWIND_NOTE),
                    box=box.SIMPLE,
                    border_style=ThemeKey.LINES,
                    style=ThemeKey.REWIND_NOTE,
                ),
                (0, 0, 0, 4),
            )
        )

        self.print()

    # ---------------------------------------------------------------------
    # Notifications
    # ---------------------------------------------------------------------

    @staticmethod
    def _is_cancelled_task_finish(event: RenderTaskFinish) -> bool:
        return event.event.task_result.strip().lower() in {"task cancelled", "task canceled"}

    def _maybe_notify_task_finish(self, event: RenderTaskFinish) -> None:
        if self._notifier is None:
            return
        if self.is_sub_agent_session(event.event.session_id):
            return
        if self._is_cancelled_task_finish(event):
            return
        body = self._compact_result_text(event.event.task_result)
        notification = Notification(
            type=NotificationType.AGENT_TASK_COMPLETE,
            title="Task Completed",
            body=body,
        )
        self._notifier.notify(notification)

    def _schedule_task_notifications(self, finished_tasks: list[RenderTaskFinish]) -> None:
        """Notify after the rendered frame is committed, without delaying its consumer."""
        if not finished_tasks:
            return

        async def notify_after_title_settles() -> None:
            # Ghostty coalesces title changes for 75ms; a retry can take 80ms.
            await asyncio.sleep(TASK_NOTIFICATION_DELAY_S)
            # Notification OSC bytes go to the raw tty. A scrollback cycle or
            # partial renderer flush may be between chunks of an ANSI escape.
            # Wait here, outside the display consumer, until a complete OSC
            # write can follow the current terminal frame.
            while not tty_state.stdout_writable() or tty_state.scrollback_write_in_flight():
                await asyncio.sleep(TASK_NOTIFICATION_TTY_POLL_S)
            for task_finish in finished_tasks:
                self._maybe_notify_task_finish(task_finish)

        task = asyncio.create_task(notify_after_title_settles())
        self._notification_tasks.add(task)
        task.add_done_callback(self._notification_tasks.discard)

    def _compact_result_text(self, text: str) -> str | None:
        stripped = text.strip()
        if not stripped:
            return None
        squashed = " ".join(stripped.split())
        if len(squashed) > 200:
            return squashed[:197] + "…"
        return squashed

    # ---------------------------------------------------------------------
    # RenderCommand executor
    # ---------------------------------------------------------------------

    def _publish_prompt_update(self, update: Callable[[], None], *, channel: str | None = None) -> None:
        if self._prompt_frame_updates is None:
            update()
        else:
            slots = self._deferred_prompt_update_slots
            if slots is not None and channel is not None and channel in slots:
                self._prompt_frame_updates[slots[channel]] = update
            else:
                if slots is not None and channel is not None:
                    slots[channel] = len(self._prompt_frame_updates)
                self._prompt_frame_updates.append(update)

    @contextmanager
    def defer_prompt_updates(self) -> Iterator[Callable[[], None]]:
        """Stage a replay's bottom UI until its scrollback commit begins."""
        if self._prompt_frame_updates is not None:
            raise RuntimeError("prompt frame already pending")
        updates: list[Callable[[], None]] = []
        self._prompt_frame_updates = updates
        self._deferred_prompt_update_slots: dict[str, int] | None = {}

        def publish() -> None:
            # Once the frame enters its terminal cycle, later status timer
            # updates belong to the live prompt, not this replay snapshot.
            self._prompt_frame_updates = None
            for update in updates:
                update()
            updates.clear()

        try:
            yield publish
        finally:
            self._prompt_frame_updates = None
            self._deferred_prompt_update_slots = None
            updates.clear()

    async def execute(self, commands: list[RenderCommand]) -> None:
        # Interactive output and layout changes share a terminal commit. Rich's
        # stdout proxy otherwise queues text while status sinks repaint immediately.
        if self._replay_mode or not isinstance(self.console.file, FlickerSafeStdoutProxy):
            pending = await self._execute_commands(commands)
            self._schedule_task_notifications(pending)
            return
        updates: list[Callable[[], None]] = []
        self._prompt_frame_updates = updates

        def publish() -> None:
            self._prompt_frame_updates = None
            for update in updates:
                update()
            updates.clear()

        try:
            with self.bulk_render_capture() as buffer:
                pending = await self._execute_commands(commands)
                if buffer.getvalue():
                    self._flush_pending_spinner_update()
            await write_scrollback_bulk(buffer.getvalue(), before_write=publish)
            self._schedule_task_notifications(pending)
        finally:
            # An interrupted terminal cycle did not commit this frame. Keep
            # the prior prompt view; the next completed frame will replace it.
            if self._prompt_frame_updates is not None:
                self._prompt_frame_updates = None
                updates.clear()

    async def _execute_commands(self, commands: list[RenderCommand]) -> list[RenderTaskFinish]:
        finished_tasks_to_notify: list[RenderTaskFinish] = []
        for cmd in commands:
            self._flush_streams_before_interleaved_output(cmd)
            self._flush_open_blocks_before(cmd)
            log_debug(
                f"{'[Cmd] [Replay]' if self._replay_mode else '[Cmd]'} [{cmd.__class__.__name__}]",
                lambda cmd=cmd: str(cmd),
                debug_type=DebugType.UI_EVENT,
            )
            match cmd:
                case RenderWelcome(event=event):
                    self.display_welcome(event)
                case RenderWelcomeContext(event=event):
                    self.display_welcome_context(event)
                case RenderUserMessage(event=event):
                    if self.display_user_message(event):
                        self._open_continuous_block(event.session_id)
                case RenderTimeMarker(label=label):
                    self.display_time_marker(label)
                case RenderTaskStart(event=event):
                    self.display_task_start(event)
                case RenderDeveloperMessage(event=event):
                    if self.display_developer_message(event):
                        self._open_continuous_block(event.session_id)
                case RenderNotice(event=event):
                    self.display_notice(event)
                case RenderAwaySummary(event=event):
                    self.display_away_summary(event)
                case RenderSideQuestion(event=event):
                    self.display_side_question(event)
                case RenderSessionStats(event=event):
                    self.display_session_stats(event)
                case RenderContextUsage(event=event):
                    self.display_context_usage(event)
                case RenderBashCommandStart(event=event):
                    self.display_bash_command_start(event)
                case AppendBashCommandOutput(event=event):
                    self.display_bash_command_delta(event)
                case RenderBashCommandEnd(event=event):
                    self.display_bash_command_end(event)
                case StartThinkingStream(session_id=session_id):
                    # Compact mode previews reasoning in the prompt's live area
                    # instead of streaming it into the scrollback.
                    if self._compact:
                        self._start_thinking_live_tail()
                    elif not self._thinking_stream.is_active:
                        self._thinking_stream.start(session_id, self._new_thinking_mdstream())
                case AppendThinking(session_id=_, content=content):
                    if self._compact:
                        self._append_thinking_live_tail(content)
                    elif self._thinking_stream.is_active:
                        self._thinking_stream.append(content)
                        if not self._replay_mode:
                            self._flush_thinking()
                case EndThinkingStream(session_id=_):
                    if self._compact:
                        self._end_thinking_live_tail()
                    else:
                        had_content = bool(self._thinking_stream.buffer.strip())
                        finalized = self._thinking_stream.finalize(
                            lambda stream, text: self._paint_final_markdown(stream, text, thinking=True)
                        )
                        if finalized and had_content:
                            self.print()
                case RenderSubAgentThinking(
                    session_id=session_id,
                    content=content,
                ):
                    self._prepare_session_block(session_id)
                    with (
                        self.console.use_theme(self.themes.thinking_markdown_theme),
                        self.session_print_context(session_id),
                    ):
                        rendered = self._replay_paint(
                            "sub-agent-thinking",
                            lambda: self._print_if_present(
                                c_thinking.render_sub_agent_thinking(content, code_theme=self.themes.code_theme)
                            ),
                            content,
                        )
                    if rendered:
                        self._last_printed_session_id = session_id
                        self._print_blank_line(session_id)
                case RenderSubAgentResponse(session_id=session_id, content=content):
                    self._prepare_session_block(session_id)
                    with self.session_print_context(session_id):
                        self.print(c_sub_agent.render_sub_agent_response(content, code_theme=self.themes.code_theme))
                        self._sessions[session_id].rendered_assistant_replies.append(content)
                    self._last_printed_session_id = session_id
                    self._print_blank_line(session_id)
                case StartAssistantStream(session_id=session_id):
                    if not self._assistant_stream.is_active:
                        self._assistant_stream.start(session_id, self._new_assistant_mdstream())
                case AppendAssistant(session_id=_, content=content):
                    if self._assistant_stream.is_active:
                        self._assistant_stream.append(content)
                        if not self._replay_mode:
                            self._flush_assistant()
                case EndAssistantStream(session_id=_):
                    had_content = bool(self._assistant_stream.buffer.strip())
                    finalized = self._assistant_stream.finalize(self._paint_final_markdown)
                    if finalized and had_content:
                        self.print()
                case RenderToolCall(event=event, shell_task=shell_task):
                    if not self._compact and self._visible(event):
                        self._prepare_session_block(event.session_id)
                    with self.session_print_context(event.session_id):
                        rendered = (
                            self.display_tool_call(event, shell_task=shell_task)
                            if shell_task is not None
                            else self.display_tool_call(event)
                        )
                    if rendered:
                        self._last_printed_session_id = event.session_id
                        self._open_continuous_block(event.session_id)
                case RenderToolResult(event=event, is_sub_agent_session=is_sub_agent_session):
                    if not self._compact and self._visible(event):
                        self._prepare_session_block(event.session_id)
                    with self.session_print_context(event.session_id):
                        rendered = self.display_tool_call_result(event, is_sub_agent=is_sub_agent_session)
                    if rendered:
                        self._last_printed_session_id = event.session_id
                        self._open_continuous_block(event.session_id)
                case RenderToolBlock() as block_cmd:
                    self.display_tool_block(block_cmd)
                case RenderCompactToolResult(event=event, arguments=arguments):
                    with self.session_print_context(event.session_id):
                        self.display_compact_tool_result(event, arguments)
                    self._open_continuous_block(event.session_id)
                case RenderTaskMetadata(event=event):
                    self.display_task_metadata(event)
                case RenderTurnTiming(label=label, duration_s=duration_s):
                    self.display_turn_timing(label, duration_s)
                case RenderTaskFileChangeSummary(event=event):
                    self.display_task_file_change_summary(event)
                case RenderSubAgentBatchSummary(summaries=summaries):
                    self.display_sub_agent_batch_summary(summaries)
                case RenderTaskFinish() as cmd_finish:
                    self.display_task_finish(cmd_finish.event, interrupted=cmd_finish.interrupted)
                    if (
                        not self._replay_mode
                        and not self.is_sub_agent_session(cmd_finish.event.session_id)
                        and not self._is_cancelled_task_finish(cmd_finish)
                        and self._notifier is not None
                        and self._notifier.enabled
                    ):
                        finished_tasks_to_notify.append(cmd_finish)
                case RenderInterrupt(session_id=session_id):
                    self.display_interrupt(session_id)
                case RenderError(event=event):
                    self.display_error(event)
                    if event.can_retry and self._visible(event):
                        self._open_continuous_block(event.session_id)
                case RenderCompactionSummary(summary=summary, kept_items_brief=kept_items_brief, session_id=session_id):
                    self.display_compaction_summary(summary, kept_items_brief, session_id=session_id)
                case RenderForkCacheHitRate(
                    fork_label=fork_label,
                    cache_read_tokens=cache_read_tokens,
                    cache_creation_tokens=cache_creation_tokens,
                    input_tokens=input_tokens,
                    cache_hit_rate=cache_hit_rate,
                    fallback_used=fallback_used,
                ):
                    self.display_fork_cache_hit_rate(
                        fork_label=fork_label,
                        cache_read_tokens=cache_read_tokens,
                        cache_creation_tokens=cache_creation_tokens,
                        input_tokens=input_tokens,
                        cache_hit_rate=cache_hit_rate,
                        fallback_used=fallback_used,
                    )
                case RenderForkSummary(
                    summary=summary,
                    source_message_count=source_message_count,
                    tokens_before=tokens_before,
                    cache_hit_rate=cache_hit_rate,
                ):
                    self.display_fork_summary(
                        summary=summary,
                        source_message_count=source_message_count,
                        tokens_before=tokens_before,
                        cache_hit_rate=cache_hit_rate,
                    )
                case RenderHandoff(summary=summary, session_id=session_id):
                    self.display_handoff(summary, session_id=session_id)
                case RenderRewind(
                    checkpoint_id=checkpoint_id,
                    note=note,
                    rationale=rationale,
                    original_user_message=original_user_message,
                    messages_discarded=messages_discarded,
                ):
                    self.display_rewind(
                        checkpoint_id=checkpoint_id,
                        note=note,
                        rationale=rationale,
                        original_user_message=original_user_message,
                        messages_discarded=messages_discarded,
                    )
                case MainTaskStatus(text=text):
                    if text != self._main_task_status:
                        self._main_task_status = text
                        self._emit_prompt_status()
                case BackgroundTasksStatus(event=event):
                    self._task_directory.update(event.tasks)
                    for task in event.tasks:
                        child_id = task.ref.session_id or f"task:{task.ref.task_id}"
                        if (
                            task.ref.kind == "agent"
                            and task.ref.owner_session_id == event.session_id
                            and (task.ref.session_id is not None or task.status not in ACTIVE_TASK_STATUSES)
                        ):
                            self._register_background_agent(child_id, task)
                case RenderTaskControlResult(event=event):
                    self.print(render_task_control(event, detail=self._detail.current))
                    self.print()
                case SpinnerStart():
                    self.spinner_start()
                case SpinnerStop():
                    self.spinner_stop()
                case SpinnerUpdate(
                    right_text=metadata_text,
                    status_lines=status_lines,
                    separator_text=separator_text,
                ):
                    self.spinner_update(
                        metadata_text,
                        status_lines,
                        separator_text,
                    )
                case PrintBlankLine(session_id=session_id):
                    self._clear_open_blocks()
                    self._print_blank_line(session_id)
                case TaskClockStart():
                    set_task_start()
                case TaskClockClear():
                    clear_task_start()
                case UpdateTerminalTitlePrefix(prefix=prefix, model_name=model_name, session_title=session_title):
                    if is_title_blinking():
                        update_blink_params(model_name=model_name, session_title=session_title)
                    else:
                        update_terminal_title(model_name, prefix=prefix, session_title=session_title)
                case StartTitleBlink(model_name=model_name, session_title=session_title):
                    start_terminal_title_blink(model_name, session_title)
                case StopTitleBlink():
                    stop_terminal_title_blink()
                case _:
                    continue

        return finished_tasks_to_notify

    async def stop(self) -> None:
        notification_tasks = tuple(self._notification_tasks)
        for task in notification_tasks:
            task.cancel()
        if notification_tasks:
            await asyncio.gather(*notification_tasks, return_exceptions=True)
        self._notification_tasks.clear()
        self._cancel_bash_live_flush()
        self._end_thinking_live_tail()
        self._cancel_spinner_flush()
        self._flush_open_blocks(scoped=False)
        self._flush_assistant()
        self._flush_thinking()
        stop_terminal_title_blink()
        with contextlib.suppress(Exception):
            self.spinner_stop()
