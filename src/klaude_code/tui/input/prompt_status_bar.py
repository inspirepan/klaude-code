"""Bottom-bar UI rendered below the REPL prompt.

Owns the stacked surfaces that appear while an agent is running: the
scrollback gap, status spinner lines, stream tail, and queued steering/follow-ups.
``PromptToolkitInput`` keeps responsibility for the prompt session, pickers,
and clipboard watcher; this module owns everything that renders below the
input.

The enclosing layout aligns the entire prompt to the available bottom row.
Windows use their current content height; spare space belongs above the whole
layout, not to accumulated per-window reservations or delayed collapse timers.
"""

from __future__ import annotations

import asyncio
import contextlib
import math
from collections.abc import Callable

from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.layout.containers import ConditionalContainer, Container, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.utils import get_cwidth
from pydantic import BaseModel

from klaude_code.const import SPINNER_BREATH_PERIOD_SECONDS, STATUS_WAITING_TEXT
from klaude_code.tui.commands import PromptStatusLine
from klaude_code.tui.input.pt_theme import CLASS_META, CLASS_TOOL_RESULT, CLASS_USER_INPUT, status_spinner_style
from klaude_code.tui.layout import (
    L0_CONTENT_PAD,
    L1_CONTENT_PAD,
    STATUS_SPINNER_MARK,
    STATUS_SUB_AGENT_PREFIX,
    STATUS_WAITING_PREFIX,
)
from klaude_code.tui.terminal.tty_state import stdout_writable

_STATUS_SPINNER_INTERVAL_SECONDS = 0.1
_STATUS_SPINNER_BREATH_TICKS = round(SPINNER_BREATH_PERIOD_SECONDS / _STATUS_SPINNER_INTERVAL_SECONDS)
_STARTUP_LOADING_TEXT = "Preparing session…"
_QUEUE_DIVIDER = "── task end ──"

# Refresh the renderer-side status snapshot every N spinner ticks instead of
# every tick. The snapshot only changes with the elapsed-time clock (second
# granularity), while each refresh re-renders the status block through Rich;
# A half-second cadence keeps the clock fresh at a fraction of the cost.
_STATUS_REFRESH_EVERY_TICKS = 5


class _BarLayout(BaseModel):
    gap: int
    head: int
    stream: int
    tail: int
    queue_gap: int
    queue: int

    @property
    def rows(self) -> int:
        return self.gap + self.head + self.stream + self.tail + self.queue_gap + self.queue


class PromptBottomBar:
    def __init__(
        self,
        *,
        invalidate: Callable[[], None],
        has_draft: Callable[[], bool] | None = None,
        refresh_status: Callable[[], None] | None = None,
        available_rows: Callable[[], int | None] | None = None,
    ) -> None:
        self._invalidate = invalidate
        self._has_draft = has_draft
        self._refresh_status = refresh_status
        self._available_rows = available_rows

        self._stream_lines: tuple[str, ...] = ()
        self._stream_style_class: str = CLASS_TOOL_RESULT
        self._status_lines: tuple[PromptStatusLine, ...] = ()
        self._metadata_footer_lines: tuple[str, ...] = ()
        self._running_separator_label: str | None = None
        self._startup_loading = False
        self._startup_loading_title: str | None = None
        self._agent_running = False
        self._pending_messages: tuple[str, ...] = ()
        self._pending_follow_ups: tuple[str, ...] = ()

        self._status_spinner_task: asyncio.Task[None] | None = None
        self._status_spinner_interval: float | None = None
        self._status_spinner_frame = 0
        self._refreshing_status = False
        self._frame_columns: int | None = None
        self._frame_layout: tuple[tuple[int, int, int, int, int, int], _BarLayout] | None = None

    # ---- public mutators -------------------------------------------------

    def set_stream_lines(
        self,
        lines: tuple[str, ...],
        *,
        end_of_stream: bool = False,
        style_class: str = CLASS_TOOL_RESULT,
    ) -> None:
        stream_lines = tuple(line for line in lines if line.strip())

        if end_of_stream:
            stream_lines = ()
        if stream_lines == self._stream_lines and style_class == self._stream_style_class:
            return
        self._stream_lines = stream_lines
        self._stream_style_class = style_class
        self._invalidate()

    def set_status_lines(
        self,
        lines: tuple[PromptStatusLine, ...],
        *,
        separator_text: str | None = None,
    ) -> None:
        status_lines = tuple(line for line in lines if line.kind != "metadata" and line.text.strip())
        metadata = tuple(line.text for line in lines if line.kind == "metadata" and line.text.strip())
        metadata = metadata or self._metadata_footer_lines
        changed = (
            status_lines != self._status_lines
            or metadata != self._metadata_footer_lines
            or separator_text != self._running_separator_label
        )
        self._status_lines = status_lines
        self._metadata_footer_lines = metadata
        self._running_separator_label = separator_text
        self._update_status_spinner()
        if changed and not self._refreshing_status:
            self._invalidate()

    def set_startup_loading(self, loading: bool) -> None:
        if self._startup_loading == loading:
            return
        self._startup_loading = loading
        self._update_status_spinner()
        self._invalidate()

    def set_agent_running(self, running: bool) -> None:
        if self._agent_running == running:
            return
        self._agent_running = running
        self._update_status_spinner()
        self._invalidate()

    def set_startup_loading_title(self, title: str | None) -> None:
        title = (title or "").strip() or None
        if title == self._startup_loading_title:
            return
        self._startup_loading_title = title
        if self._startup_loading:
            self._invalidate()

    def set_pending_messages(self, messages: tuple[str, ...]) -> None:
        pending_messages = tuple(message for message in messages if message.strip())
        if pending_messages == self._pending_messages:
            return
        self._pending_messages = pending_messages
        self._invalidate()

    @property
    def has_pending_messages(self) -> bool:
        return bool(self._pending_messages or self._pending_follow_ups)

    def set_pending_follow_ups(self, messages: tuple[str, ...]) -> None:
        messages = tuple(message for message in messages if message.strip())
        if messages == self._pending_follow_ups:
            return
        self._pending_follow_ups = messages
        self._invalidate()

    @property
    def running_separator_label(self) -> str | None:
        return self._running_separator_label

    @property
    def metadata_footer_lines(self) -> tuple[str, ...]:
        return self._metadata_footer_lines

    def reserved_layout_rows(self) -> int:
        """Return the current number of rows reserved by build_containers()."""
        return self._layout().rows

    def begin_frame(self, columns: int) -> None:
        self._frame_columns = columns
        self._frame_layout = None

    def end_frame(self) -> None:
        self._frame_columns = None
        self._frame_layout = None

    def _layout(self) -> _BarLayout:
        if self._frame_columns is None:
            return self._compute_layout()
        key = (
            self._frame_columns,
            id(self._status_lines),
            len(self._metadata_footer_lines),
            len(self._stream_lines),
            len(self._pending_messages),
            len(self._pending_follow_ups),
        )
        if self._frame_layout is None or self._frame_layout[0] != key:
            self._frame_layout = (key, self._compute_layout())
        return self._frame_layout[1]

    def _compute_layout(self) -> _BarLayout:
        steering_count = len(self._pending_messages)
        follow_up_count = len(self._pending_follow_ups)
        pending_count = steering_count + follow_up_count
        both = bool(steering_count and follow_up_count)
        head_lines = self._status_head_lines()
        tail_lines = self._status_tail_lines()
        remaining = self._available_rows() if self._available_rows is not None else None
        # The divider shares the item budget, so count it as a candidate row.
        item_capacity = pending_count + int(both)
        if remaining is None:
            visible_steering, visible_follow_ups, divider = self._visible_queue(item_capacity)
            queue = 1 + visible_steering + visible_follow_ups + int(divider) if pending_count else 0
            return _BarLayout(
                gap=1,
                head=max(1, len(head_lines)),
                stream=len(self._stream_lines),
                tail=len(tail_lines),
                queue_gap=int(bool(pending_count)),
                queue=queue,
            )

        remaining = max(0, remaining)
        # The editor is budgeted by the parent. Keep its main status row first;
        # on the smallest terminals the cosmetic scrollback gap yields.
        queue_minimum = int(bool(pending_count) and remaining > 1)
        head = min(remaining - queue_minimum, max(1, min(len(head_lines), 3)))
        remaining -= head
        queue_header = int(bool(pending_count) and remaining > 0)
        remaining -= queue_header
        gap = int(remaining > 0)
        remaining -= gap
        queue_gap = int(bool(pending_count) and remaining > 0)
        remaining -= queue_gap

        # Queue entries are previews. Keep the live status and stream before
        # spending the remaining rows on them; both previews report omissions.
        tail = min(len(tail_lines), remaining)
        remaining -= tail
        stream = min(len(self._stream_lines), remaining)
        remaining -= stream
        visible_steering, visible_follow_ups, divider = self._visible_queue(min(item_capacity, remaining))
        queue = queue_header + visible_steering + visible_follow_ups + int(divider)
        return _BarLayout(gap=gap, head=head, stream=stream, tail=tail, queue_gap=queue_gap, queue=queue)

    def _visible_queue(self, item_rows: int) -> tuple[int, int, bool]:
        """Split the item budget in consumption order.

        Steering is admitted at the next safe step and always drains before
        follow-ups, which wait for task end. The returned divider flag says
        whether the block shows both groups, so a clipped list never leaves a
        divider without a follow-up under it.
        """
        steering_count = len(self._pending_messages)
        follow_up_count = len(self._pending_follow_ups)
        if item_rows <= 0:
            return 0, 0, False
        if not steering_count:
            return 0, min(follow_up_count, item_rows), False
        if not follow_up_count:
            return min(steering_count, item_rows), 0, False

        visible_steering = min(steering_count, item_rows)
        remaining = item_rows - visible_steering
        visible_follow_ups = min(follow_up_count, max(0, remaining - 1))
        if visible_follow_ups == 0:
            return visible_steering, 0, False
        return visible_steering, visible_follow_ups, True

    # ---- layout integration ---------------------------------------------

    def build_containers(self) -> list[Container]:
        stream_window = Window(
            content=FormattedTextControl(self._get_stream_fragments),
            height=lambda: self._layout().stream,
            dont_extend_height=True,
        )
        status_window = Window(
            content=FormattedTextControl(self._get_status_fragments),
            height=self._status_head_height,
            dont_extend_height=True,
        )
        # Child-agent rows and the task footer sit below the live tail, so the
        # main agent's thinking preview stays directly under its own status line.
        status_tail_window = Window(
            content=FormattedTextControl(self._get_status_tail_fragments),
            height=lambda: self._layout().tail,
            dont_extend_height=True,
        )
        queue_window = Window(
            content=FormattedTextControl(self._get_pending_message_fragments),
            height=self._pending_window_height,
            dont_extend_height=True,
        )

        stream_visible = Condition(lambda: self._layout().stream > 0)
        return [
            ConditionalContainer(_spacer(), filter=Condition(lambda: self._layout().gap > 0)),
            ConditionalContainer(status_window, filter=Condition(lambda: self._layout().head > 0)),
            ConditionalContainer(stream_window, filter=stream_visible),
            ConditionalContainer(status_tail_window, filter=Condition(lambda: self._layout().tail > 0)),
            ConditionalContainer(_spacer(), filter=Condition(lambda: self._layout().queue_gap > 0)),
            ConditionalContainer(queue_window, filter=Condition(lambda: self._layout().queue > 0)),
        ]

    # ---- lifecycle -------------------------------------------------------

    def stop(self) -> None:
        self._cancel_status_spinner()

    # ---- fragment generators --------------------------------------------

    def _get_stream_fragments(self) -> StyleAndTextTuples:
        columns = _available_columns()
        fragments: StyleAndTextTuples = []
        limit = self._layout().stream
        visible = self._stream_lines[-limit:] if limit else ()
        omitted = len(self._stream_lines) - len(visible)
        if omitted and limit == 1:
            return [(CLASS_META, _truncate_line(f"… {omitted} earlier · {visible[-1]}", max(1, columns)))]
        if omitted:
            fragments.append((CLASS_META, f"… {omitted + 1} earlier live lines"))
            visible = visible[1:]
        for index, line in enumerate(visible):
            if index or (omitted and fragments):
                fragments.append(("", "\n"))
            fragments.append((self._stream_style_class, _truncate_line(line, max(1, columns))))
        return fragments

    def _status_window_height(self) -> int:
        return self._layout().head + self._layout().tail

    def _visible_status_lines(self) -> tuple[PromptStatusLine, ...]:
        return self._status_lines

    def _status_head_lines(self) -> tuple[PromptStatusLine, ...]:
        """Leading rows that carry the plain spinner: the main agent and `/btw` asides."""
        lines = self._visible_status_lines()
        count = 0
        while count < len(lines) and lines[count].show_spinner and not lines[count].inline_spinner:
            count += 1
        return lines[:count]

    def _status_tail_lines(self) -> tuple[PromptStatusLine, ...]:
        return self._visible_status_lines()[len(self._status_head_lines()) :]

    def _status_head_height(self) -> int:
        return self._layout().head

    def _pending_window_height(self) -> int:
        return self._layout().queue

    def _pending_block_height(self) -> int:
        return self._layout().queue_gap + self._layout().queue

    def _get_status_fragments(self) -> StyleAndTextTuples:
        fragments: StyleAndTextTuples = []
        head_lines = self._status_head_lines()
        limit = self._layout().head
        visible_lines = head_lines[:limit]
        show_waiting = bool(not self._visible_status_lines() and not self._startup_loading and self._agent_running)
        if not visible_lines:
            if self._startup_loading:
                loading_text = _STARTUP_LOADING_TEXT
                if self._startup_loading_title:
                    loading_text = f"Preparing session · {_truncate_line(self._startup_loading_title, 48)}…"
                fragments.extend([self._spinner_fragment(), (CLASS_META, loading_text)])
                return fragments
            # A task has been submitted but no status snapshot has arrived yet
            # (agent runtime is still starting up). Show the waiting text
            # immediately so submission feedback is not tied to backend
            # startup latency.
            if show_waiting:
                fragments.extend([self._spinner_fragment(), (CLASS_META, STATUS_WAITING_TEXT)])
            return fragments
        if len(head_lines) > limit and limit > 1:
            fragments = self._append_status_line_fragments(fragments, visible_lines[:-1])
            fragments.append(("", "\n"))
            fragments.append((CLASS_META, f"… {len(head_lines) - limit + 1} more active statuses"))
            return fragments
        return self._append_status_line_fragments(fragments, visible_lines)

    def _get_status_tail_fragments(self) -> StyleAndTextTuples:
        lines = self._status_tail_lines()
        limit = self._layout().tail
        if len(lines) > limit and limit:
            if limit == 1:
                prefix = f"… {len(lines) - 1} more · "
                return self._append_status_line_fragments([(CLASS_META, prefix)], lines[-1:])
            kept = lines[: limit - 2]
            fragments = self._append_status_line_fragments([], kept)
            if fragments:
                fragments.append(("", "\n"))
            fragments.append((CLASS_META, f"… {len(lines) - len(kept) - 1} more status lines"))
            fragments.append(("", "\n"))
            fragments = self._append_status_line_fragments(fragments, (lines[-1],))
            return fragments
        return self._append_status_line_fragments([], lines[:limit])

    def _spinner_fragment(self, prefix: str = f"{STATUS_SPINNER_MARK} ") -> tuple[str, str]:
        phase = self._status_spinner_frame / _STATUS_SPINNER_BREATH_TICKS
        intensity = (1.0 - math.cos(math.tau * phase)) / 2.0
        return status_spinner_style(intensity), prefix

    def _append_status_line_fragments(
        self, fragments: StyleAndTextTuples, lines: tuple[PromptStatusLine, ...]
    ) -> StyleAndTextTuples:
        for index, line in enumerate(lines):
            if index:
                fragments.append(("", "\n"))
            if line.waiting:
                fragments.append((CLASS_META, STATUS_WAITING_PREFIX))
            elif line.inline_spinner:
                fragments.append(self._spinner_fragment(STATUS_SUB_AGENT_PREFIX))
            elif line.show_spinner:
                fragments.append(self._spinner_fragment())
            if line.fragments:
                fragments.extend(line.fragments)
            else:
                fragments.append((CLASS_META, line.text))
        return fragments

    def _get_pending_message_fragments(self) -> StyleAndTextTuples:
        count = len(self._pending_messages) + len(self._pending_follow_ups)
        if not count:
            return []
        columns = _available_columns()
        layout = self._layout()
        visible_steering, visible_follow_ups, divider = self._visible_queue(max(0, layout.queue - 1))
        visible_count = visible_steering + visible_follow_ups
        fragments: StyleAndTextTuples = [
            (CLASS_META, _truncate_line(f"{L0_CONTENT_PAD}{self._pending_header(count - visible_count)}", columns))
        ]
        index = 0
        for message in self._pending_messages[:visible_steering]:
            index += 1
            fragments.extend(self._pending_entry_fragments(index, message, columns))
        if divider:
            fragments.append(("", "\n"))
            fragments.append((CLASS_META, _truncate_line(f"{L1_CONTENT_PAD}{_QUEUE_DIVIDER}", columns)))
        for message in self._pending_follow_ups[:visible_follow_ups]:
            index += 1
            fragments.extend(self._pending_entry_fragments(index, message, columns))
        return fragments

    def _pending_header(self, hidden_count: int) -> str:
        steering_count = len(self._pending_messages)
        follow_up_count = len(self._pending_follow_ups)
        if steering_count and follow_up_count:
            header = (
                f"Queued {steering_count + follow_up_count} · {steering_count} steering · {follow_up_count} follow-up"
            )
        elif steering_count:
            header = f"Steering ({steering_count} pending) · next safe step"
        else:
            header = f"Follow-up ({follow_up_count} pending) · at task end"
        # Keep the omission count ahead of the hint so a narrow terminal
        # truncates the hint instead of the count.
        if hidden_count:
            header += f" · {hidden_count} more"
        recall_key = "alt-↑" if self._has_draft is not None and self._has_draft() else "↑"
        return f"{header} · {recall_key} to move messages to input"

    def _pending_entry_fragments(self, index: int, message: str, columns: int) -> StyleAndTextTuples:
        prefix = f"{L1_CONTENT_PAD}{index}. "
        preview = " ".join(message.split())
        available = max(1, columns - get_cwidth(prefix))
        return [
            ("", "\n"),
            (CLASS_META, prefix),
            (CLASS_USER_INPUT, _truncate_line(preview, available)),
        ]

    # ---- spinner task ----------------------------------------------------

    def _has_animated_status(self) -> bool:
        if not self._status_lines:
            return self._startup_loading or self._agent_running
        return any(not line.waiting and (line.show_spinner or line.inline_spinner) for line in self._status_lines)

    def _update_status_spinner(self) -> None:
        if self._has_animated_status():
            interval = _STATUS_SPINNER_INTERVAL_SECONDS
        elif self._refresh_status is not None and (
            (self._agent_running and self._running_separator_label)
            or any(line.refresh_elapsed for line in self._status_lines)
        ):
            interval = 1.0
        else:
            self._cancel_status_spinner()
            return
        if self._status_spinner_interval == interval and self._status_spinner_task is not None:
            return
        self._cancel_status_spinner()
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._status_spinner_interval = interval
        self._status_spinner_task = loop.create_task(self._spin_status(interval))

    async def _spin_status(self, interval: float) -> None:
        animate = interval == _STATUS_SPINNER_INTERVAL_SECONDS
        tick = 0
        while True:
            await asyncio.sleep(interval)
            if not stdout_writable():
                continue
            if not animate:
                # The elapsed clock can still change on an otherwise static row.
                if self._refresh_status is not None:
                    with contextlib.suppress(Exception):
                        self._refresh_status()
                continue
            self._status_spinner_frame = (self._status_spinner_frame + 1) % _STATUS_SPINNER_BREATH_TICKS
            tick += 1
            if self._refresh_status is not None and tick % _STATUS_REFRESH_EVERY_TICKS == 0:
                self._refreshing_status = True
                try:
                    with contextlib.suppress(Exception):
                        self._refresh_status()
                finally:
                    self._refreshing_status = False
            with contextlib.suppress(Exception):
                self._invalidate()

    def _cancel_status_spinner(self) -> None:
        task = self._status_spinner_task
        if task is None:
            return
        self._status_spinner_task = None
        self._status_spinner_interval = None
        if not task.done():
            task.cancel()


def _spacer() -> Window:
    return Window(content=FormattedTextControl(""), height=1, dont_extend_height=True)


def _available_columns() -> int:
    try:
        return max(1, get_app().output.get_size().columns)
    except Exception:
        return 80


def _truncate_line(line: str, max_width: int) -> str:
    width = sum(get_cwidth(char) for char in line)
    if width <= max_width:
        return line
    if max_width <= 0:
        return ""
    if max_width == 1:
        return "…"

    remaining = max_width - get_cwidth("…")
    result: list[str] = []
    for char in line:
        char_width = get_cwidth(char)
        if char_width > remaining:
            break
        result.append(char)
        remaining -= char_width
    return f"{''.join(result)}…"
