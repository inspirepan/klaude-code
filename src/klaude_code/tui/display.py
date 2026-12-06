from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable, Coroutine, Sequence
from typing import Any

from klaude_code.control.event_tape import EventTape, apply_retractions
from klaude_code.log import DebugType, is_debug_enabled, log_debug
from klaude_code.protocol import events
from klaude_code.tui.commands import PromptStatusLine
from klaude_code.tui.components.background_tasks import TaskDirectory
from klaude_code.tui.diagnostics import LoopStallSampler, diagnostic_phase, log_event_stage
from klaude_code.tui.input.flicker_safe_stdout import write_scrollback_bulk
from klaude_code.tui.machine import DisplayStateMachine, is_cancelled_task_result
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.terminal.notifier import Notification, NotificationType, TerminalNotifier
from klaude_code.tui.terminal.title import (
    clear_terminal_title_locator,
    locate_terminal_title,
    update_terminal_title,
)
from klaude_code.tui.terminal.tty_state import scrollback_write_in_flight, stdout_writable
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail


class TUIDisplay:
    """Interactive terminal display using Rich for rendering."""

    _CONTINUE_PROMPT_SUGGESTION = "/continue"

    def __init__(
        self,
        theme: str | None = None,
        notifier: TerminalNotifier | None = None,
        on_prompt_suggestion: Callable[[str | None], None] | None = None,
        on_status_update: Callable[[tuple[PromptStatusLine, ...], str | None], None] | None = None,
        on_stream_update: Callable[[tuple[str, ...], bool, str], None] | None = None,
    ):
        self._notifier = notifier or TerminalNotifier()
        # One holder, shared: the machine decides which commands to emit and the
        # renderer decides how to draw them, and a mismatch paints a mixed transcript.
        self._detail = TranscriptDetail()
        task_directory = TaskDirectory()
        self._machine = DisplayStateMachine(
            detail=self._detail, message_target_label=task_directory.message_target_label
        )
        self._renderer = TUICommandRenderer(
            theme=theme,
            notifier=self._notifier,
            status_sink=on_status_update,
            stream_sink=on_stream_update,
            detail=self._detail,
            task_directory=task_directory,
        )
        self._on_prompt_suggestion = on_prompt_suggestion
        self._interrupt_prompt_suggestion_session_id: str | None = None

        self._sigint_toast_clear_handle: asyncio.Handle | None = None
        # Toast callbacks and event consumption both change the machine and
        # renderer. Keep that whole transition/commit pair in arrival order.
        self._display_lock = asyncio.Lock()
        self._display_tail: asyncio.Future[None] | None = None
        self._stopped = False
        self._sigint_toast_generation = 0
        self._bg_tasks: set[asyncio.Task[None]] = set()
        # Everything the display has consumed, so a transcript rebuild (ctrl-o
        # detail toggle, /refresh) can repaint the screen without asking the
        # runtime — including in-flight turns that are not persisted yet.
        self._tape = EventTape()

    @property
    def detail(self) -> TranscriptDetail:
        return self._detail

    @property
    def transcript_detail(self) -> Detail:
        return self._detail.current

    @property
    def compact_transcript(self) -> bool:
        return self._detail.is_compact

    @property
    def diffs_expanded(self) -> bool:
        return self._detail.diffs_expanded

    def task_attention(self) -> dict[str, str]:
        return self._machine.task_attention()

    def locate_session(self) -> None:
        locate_terminal_title()
        if stdout_writable() and not scrollback_write_in_flight():
            self._notifier.notify(
                Notification(type=NotificationType.LOCATE_SESSION, title="Session open in this terminal")
            )

    def _create_bg_task(self, coro: Coroutine[Any, Any, None]) -> asyncio.Task[None]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    def _reserve_display_operation(self) -> tuple[asyncio.Future[None] | None, Callable[[], None]]:
        """Reserve FIFO position before an async task gets CPU time."""
        previous = self._display_tail
        complete: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._display_tail = complete

        def release() -> None:
            if complete.done():
                return
            if previous is not None and not previous.done():
                previous.add_done_callback(lambda _future: release())
            else:
                complete.set_result(None)

        return previous, release

    def _queue_display_change(self, change: Callable[[], Awaitable[None]]) -> None:
        previous, release = self._reserve_display_operation()

        async def apply() -> None:
            try:
                if previous is not None:
                    await asyncio.shield(previous)
                async with self._display_lock:
                    if not self._stopped:
                        await change()
            finally:
                release()

        task = self._create_bg_task(apply())
        # A task cancelled before its first step never reaches its finally.
        task.add_done_callback(lambda _task: release())

    async def consume_envelope(self, envelope: events.EventEnvelope) -> None:
        previous, release = self._reserve_display_operation()
        try:
            log_event_stage("display.wait", envelope)
            if previous is not None:
                await asyncio.shield(previous)
            async with self._display_lock:
                if self._stopped:
                    return
                with diagnostic_phase("display.consume", envelope.session_id, envelope=envelope):
                    await self._consume_envelope_locked(envelope)
        finally:
            release()

    async def _consume_envelope_locked(self, envelope: events.EventEnvelope) -> None:
        event = envelope.event
        if isinstance(event, events.ReplayHistoryEvent):
            self._renderer.clear_replay_cache()
            self._tape.record(event)
            # Persisted-history replay: live-turn events follow on the live
            # stream, so dangling "active" states are stale (killed sessions).
            await self._render_events_to_scrollback(event.events, clear_screen=False, drop_dangling_tasks=True)
            self._restore_prompt_suggestion_from_replay(event.events)
            return

        log_debug(
            f"[{event.__class__.__name__}]",
            lambda: event.model_dump_json(exclude_none=True),
            debug_type=DebugType.UI_EVENT,
        )
        # Display-local control events: not recorded on the tape (they describe
        # the rebuild, not the transcript) and handled inside this serialized
        # consumer so a rebuild can never interleave with a live event.
        if isinstance(event, events.ToggleTranscriptDetailEvent):
            self._detail.toggle()
            await self._render_events_to_scrollback(apply_retractions(self._tape.snapshot()), clear_screen=True)
            return
        if isinstance(event, events.ToggleDiffDetailEvent):
            if not self.compact_transcript:
                # Full detail always expands diffs; update preference without repainting.
                self._machine.toggle_diff_preference()
                return
            self._detail.toggle_diffs()
            await self._render_events_to_scrollback(apply_retractions(self._tape.snapshot()), clear_screen=True)
            return
        if isinstance(event, events.RefreshDisplayEvent):
            await self._render_events_to_scrollback(apply_retractions(self._tape.snapshot()), clear_screen=True)
            return
        if isinstance(event, events.UserMessageRetractedEvent):
            # A transcript event (recorded so later rebuilds keep hiding the
            # turn), but rendered as a full repaint: the retracted turn is
            # already on screen, so erasing it needs a clear + re-render, not
            # a state-machine transition.
            self._tape.record(event)
            self._renderer.clear_replay_cache()
            await self._render_events_to_scrollback(apply_retractions(self._tape.snapshot()), clear_screen=True)
            return

        if isinstance(event, (events.WelcomeEvent, events.RewindEvent)):
            self._renderer.clear_replay_cache()
        self._handle_prompt_suggestion_event(event)
        if self._machine.handles(type(event)) and not isinstance(event, events.SessionStatusEvent):
            self._tape.record(event)
        commands = self._machine.transition(event)
        if commands:
            await self._renderer.execute(commands)

    async def _render_events_to_scrollback(
        self, items: Sequence[events.Event], *, clear_screen: bool, drop_dangling_tasks: bool = False
    ) -> None:
        """Rebuild machine state and scrollback from `items` in one bulk paint.

        Used both to consume a ReplayHistoryEvent (append below the banner) and
        to repaint the whole screen from the tape (toggle / refresh, with
        clear). The machine re-runs every event with live semantics, so after
        the rebuild its state matches what live consumption had built — open
        streams and running sub-agents included — and subsequent live events
        continue seamlessly.
        """
        # Keep the old prompt frame visible while the transcript is rebuilt.
        # Publish the final bottom snapshot in the same terminal cycle as the
        # new scrollback; intermediate replay states never reach the prompt.
        with self._renderer.defer_prompt_updates() as publish_prompt:
            self._renderer.set_stream_renderable(None)
            self._renderer.set_replay_mode(True)
            self._renderer.reset_replay_state()
            try:
                # Render into memory first, yielding periodically so a long
                # rebuild does not starve the event loop. Routing
                # per-event output through the stdout proxy instead paints the
                # history as dozens of frame-sized chunks, each paying a CPR
                # round trip and a bottom-UI redraw.
                with self._renderer.bulk_render_capture() as buffer:
                    await self._renderer.execute(self._machine.begin_rebuild())
                    for index, item in enumerate(items):
                        log_debug(
                            f"[Rebuild] [{item.__class__.__name__}]",
                            lambda item=item: item.model_dump_json(exclude_none=True),
                            debug_type=DebugType.UI_EVENT,
                        )

                        commands = self._machine.transition_rebuild(item)
                        if commands:
                            await self._renderer.execute_replay_event(commands, index)
                        if index % 16 == 15:
                            await asyncio.sleep(0)
                    await self._renderer.execute(self._machine.end_rebuild(drop_dangling_tasks=drop_dangling_tasks))
                    self._renderer.flush_rebuild_tails()
                await write_scrollback_bulk(
                    buffer.getvalue(),
                    clear_screen=clear_screen,
                    before_write=publish_prompt,
                )
            finally:
                self._renderer.set_replay_mode(False)

    def _set_prompt_suggestion(self, text: str | None) -> None:
        if self._on_prompt_suggestion is None:
            return
        with contextlib.suppress(Exception):
            self._on_prompt_suggestion(text)

    def _handle_prompt_suggestion_event(self, event: events.Event) -> None:
        match event:
            case events.PromptSuggestionReadyEvent() as e:
                self._interrupt_prompt_suggestion_session_id = None
                self._set_prompt_suggestion(e.text)
            case events.PromptSuggestionClearedEvent():
                self._interrupt_prompt_suggestion_session_id = None
                self._set_prompt_suggestion(None)
            case events.InterruptEvent() as e:
                self._interrupt_prompt_suggestion_session_id = e.session_id if e.show_notice else None
            case events.TaskFinishEvent() as e:
                if self._interrupt_prompt_suggestion_session_id != e.session_id:
                    return
                self._interrupt_prompt_suggestion_session_id = None
                if is_cancelled_task_result(e.task_result):
                    self._set_prompt_suggestion(self._CONTINUE_PROMPT_SUGGESTION)
            case events.UserMessageEvent():
                self._interrupt_prompt_suggestion_session_id = None
            case _:
                pass

    def _restore_prompt_suggestion_from_replay(self, replay_events: list[events.ReplayEventUnion]) -> None:
        """Pre-fill the input placeholder with the last still-valid suggestion.

        A suggestion is invalidated by any later UserMessageEvent in the same
        replay stream (mirrors the live ``PromptSuggestionClearedEvent`` that
        fires on a new step but is not persisted). Interrupted cancelled tasks
        synthesize the same ``/continue`` fallback used by live display events
        when the task had already produced visible output.
        """
        if self._on_prompt_suggestion is None:
            return
        suggestion: str | None = None
        interrupt_session_id: str | None = None
        for item in replay_events:
            if isinstance(item, events.PromptSuggestionReadyEvent):
                suggestion = item.text
                interrupt_session_id = None
            elif isinstance(item, events.UserMessageEvent):
                suggestion = None
                interrupt_session_id = None
            elif isinstance(item, events.InterruptEvent):
                suggestion = None
                interrupt_session_id = item.session_id if item.show_notice else None
            elif isinstance(item, events.TaskFinishEvent) and interrupt_session_id == item.session_id:
                suggestion = self._CONTINUE_PROMPT_SUGGESTION if is_cancelled_task_result(item.task_result) else None
                interrupt_session_id = None
        if suggestion is None:
            return
        self._set_prompt_suggestion(suggestion)

    async def start(self) -> None:
        self._create_bg_task(self._watch_event_loop_stalls())

    @staticmethod
    async def _watch_event_loop_stalls(*, interval: float = 0.5, threshold: float = 1.0) -> None:
        """Log loop stalls after recovery and sample the blocked stack in debug mode.

        A stall here means something synchronous held the loop — typically a
        blocking fd-1 write into a terminal that stopped draining the pty.
        The log line lands once the loop resumes, giving forensics for
        'display frozen but session kept running' reports.
        """

        loop = asyncio.get_running_loop()
        last = loop.time()
        sampler = LoopStallSampler(interval=interval, threshold=threshold) if is_debug_enabled() else None
        if sampler is not None:
            sampler.start()
        try:
            while True:
                await asyncio.sleep(interval)
                now = loop.time()
                if sampler is not None:
                    sampler.beat()
                gap = now - last - interval
                if gap > threshold:
                    log_debug(
                        f"[watchdog] event loop stalled for {gap:.1f}s",
                        debug_type=DebugType.EXECUTION,
                    )
                last = now
        finally:
            if sampler is not None:
                sampler.close()

    async def stop(self) -> None:
        clear_terminal_title_locator()
        self._stopped = True
        self._sigint_toast_generation += 1
        if self._sigint_toast_clear_handle is not None:
            with contextlib.suppress(Exception):
                self._sigint_toast_clear_handle.cancel()
            self._sigint_toast_clear_handle = None

        tasks = list(self._bg_tasks)
        for task in tasks:
            with contextlib.suppress(Exception):
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        if self._display_tail is not None:
            await asyncio.shield(self._display_tail)
        async with self._display_lock:
            await self._renderer.stop()

    def show_sigint_exit_toast(self, *, window_seconds: float = 2.0) -> None:
        """Show a transient ctrl-c hint in the TUI status line."""

        if self._stopped:
            return
        self._sigint_toast_generation += 1
        generation = self._sigint_toast_generation

        async def _apply_show() -> None:
            if generation == self._sigint_toast_generation:
                await self._renderer.execute(self._machine.show_sigint_exit_toast())

        async def _apply_clear() -> None:
            if generation == self._sigint_toast_generation:
                await self._renderer.execute(self._machine.clear_sigint_exit_toast())

        loop = asyncio.get_running_loop()
        self._queue_display_change(_apply_show)

        if self._sigint_toast_clear_handle is not None:
            with contextlib.suppress(Exception):
                self._sigint_toast_clear_handle.cancel()
            self._sigint_toast_clear_handle = None

        def _schedule_clear() -> None:
            self._queue_display_change(_apply_clear)

        self._sigint_toast_clear_handle = loop.call_later(window_seconds, _schedule_clear)

    def _apply_sync_display_change(self, change: Callable[[], None]) -> None:
        """Keep synchronous prompt callbacks out of an in-flight frame."""
        if self._stopped:
            return
        if (self._display_tail is None or self._display_tail.done()) and not self._display_lock.locked():
            change()
            return

        async def apply_later() -> None:
            change()

        self._queue_display_change(apply_later)

    def hide_progress_ui(self, *, flush_open_blocks: bool = True) -> None:
        """Stop transient Rich UI elements before prompt-toolkit takes control."""

        def hide() -> None:
            with contextlib.suppress(Exception):
                self._renderer.spinner_stop()
            if flush_open_blocks:
                with contextlib.suppress(Exception):
                    self._renderer.flush_open_blocks(scoped=False)

        self._apply_sync_display_change(hide)

    def show_progress_ui(self) -> None:
        """Restore bottom status line after temporary interactive prompts."""

        def show() -> None:
            with contextlib.suppress(Exception):
                self._renderer.spinner_start()

        self._apply_sync_display_change(show)

    def set_prompt_status_active(self, active: bool) -> None:
        """Route live status updates into the prompt-toolkit footer while it owns input."""

        def set_active() -> None:
            with contextlib.suppress(Exception):
                self._renderer.set_prompt_status_active(active)

        self._apply_sync_display_change(set_active)

    def refresh_prompt_status(self) -> None:
        """Refresh the prompt-toolkit status snapshot from the current Rich status state."""

        def refresh() -> None:
            with contextlib.suppress(Exception):
                self._renderer.refresh_prompt_status()

        self._apply_sync_display_change(refresh)

    def set_theme(self, theme: str | None) -> None:
        """Swap the rich palette at runtime; pair with a RefreshDisplayEvent
        so the already-printed transcript repaints in the new colors."""
        self._apply_sync_display_change(lambda: self._renderer.set_theme(theme))

    def set_model_name(self, model_name: str | None) -> None:
        """Set model name for terminal title updates."""

        def set_model() -> None:
            self._machine.set_model_name(model_name)
            update_terminal_title(
                model_name,
                prefix=self._machine.terminal_title_prefix,
                session_title=self._machine.session_title,
            )

        self._apply_sync_display_change(set_model)

    def notify_ask_user_question(self, *, question_count: int, headers: list[str] | None = None) -> None:
        if question_count <= 0:
            return
        noun = "question" if question_count == 1 else "questions"
        body = f"{question_count} {noun} waiting for your answer"
        if headers:
            body += f": {' / '.join(headers)}"
        self._notifier.notify(
            Notification(
                type=NotificationType.ASK_USER_QUESTION,
                title="Input Required",
                body=body,
            )
        )
