"""REPL keyboard bindings for prompt_toolkit.

This module provides the factory function to create key bindings for the REPL input,
with dependencies injected to avoid circular imports.
"""

from __future__ import annotations

import contextlib
import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast

from prompt_toolkit.application.current import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.completion import Completion
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Always, Condition, Filter
from prompt_toolkit.filters.app import has_completions, is_searching
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys

from klaude_code.tui.input.completers import AT_TOKEN_PATTERN, _is_at_effective_line_start, _SearchableCompletion
from klaude_code.tui.input.drag_drop import convert_dropped_text
from klaude_code.tui.input.images import IMAGE_MARKER_RE
from klaude_code.tui.input.input_highlighter import snap_out_of_folded_marker
from klaude_code.tui.input.paste import PASTE_MARKER_RE, store_paste
from klaude_code.tui.terminal import clipboard
from klaude_code.tui.workspace import active_work_dir

_QUEUED_MESSAGE_SEPARATOR_RE = re.compile(r"(?im)^\s*---(?:\s+split)?\s*---\s*$|^\s*---\s*$")
_EXPLICIT_QUEUED_MESSAGE_SEPARATOR_RE = re.compile(r"(?im)^\s*---\s+split\s*---\s*$")


def copy_to_clipboard(text: str) -> bool:
    return clipboard.copy_text(text)


def _selected_completion(buf: Buffer) -> Completion | None:
    state = buf.complete_state
    if state is not None and state.completions:
        return state.current_completion or state.completions[0]
    return None


def completion_submits_on_enter(buf: Buffer) -> bool:
    completion = _selected_completion(buf)
    if not isinstance(completion, _SearchableCompletion) or not completion.submit_on_enter:
        return False
    doc = buf.document
    before = doc.current_line_before_cursor
    return (
        not doc.text_after_cursor
        and before.lstrip().startswith("/")
        and completion.start_position == -len(before)
        and _is_at_effective_line_start(doc)
    )


def create_key_bindings(
    capture_clipboard_tag: Callable[[], str | None],
    *,
    input_enabled: Filter | None = None,
    open_model_picker: Callable[[], None] | None = None,
    cycle_effort: Callable[[], None] | None = None,
    open_external_editor: Callable[[], None] | None = None,
    open_history_picker: Callable[[], None] | None = None,
    open_shortcut_help: Callable[[], None] | None = None,
    get_prompt_suggestion: Callable[[], str | None] | None = None,
    dequeue_pending_messages: Callable[[], Awaitable[tuple[str, ...]]] | None = None,
    mark_dequeued_messages_for_edit: Callable[[str], None] | None = None,
    has_pending_messages: Callable[[], bool] | None = None,
    is_agent_running: Callable[[], bool] | None = None,
    request_interrupt: Callable[[], None] | None = None,
    is_interrupt_available: Callable[[], bool] | None = None,
    request_toggle_transcript: Callable[[], None] | None = None,
    request_toggle_diffs: Callable[[], None] | None = None,
    on_color_scheme_change: Callable[[str], None] | None = None,
    paste_dir: Path | None = None,
    set_follow_up_submission: Callable[[bool], None] | None = None,
    show_toast: Callable[[str], None] | None = None,
    confirm_idle_exit: Callable[[KeyPressEvent], None] | None = None,
    confirm_idle_rewind: Callable[[bool], None] | None = None,
    completion_panel_visible: Callable[[], bool] | None = None,
) -> KeyBindings:
    """Create REPL key bindings with injected dependencies.

    Args:
        capture_clipboard_tag: Callable to capture clipboard image and return [image ...] marker
        get_prompt_suggestion: Returns the currently active predicted-next-prompt,
            or None when there is nothing to suggest.
        dequeue_pending_messages: Pops all queued messages from the Runtime and
            returns the confirmed texts (empty when the drain got there first).
        has_pending_messages: Returns True while queued messages are available.
        is_agent_running: Returns True while Tab can switch between steering and `/btw` input.
        request_interrupt: Requests interruption of the currently running agent task.
        is_interrupt_available: Returns True while Escape can interrupt a task.
        on_color_scheme_change: Called with "dark"/"light" when the terminal
            pushes a mode-2031 color-scheme report (system theme switch).

    Returns:
        KeyBindings instance with all REPL handlers configured
    """
    kb = KeyBindings()
    enabled = input_enabled if input_enabled is not None else Always()
    agent_running = Condition(lambda: is_agent_running is not None and is_agent_running())

    has_text = Condition(lambda: bool(get_app().current_buffer.text))
    has_no_text = Condition(lambda: not bool(get_app().current_buffer.text))
    can_interrupt = Condition(
        lambda: request_interrupt is not None and (is_interrupt_available is None or is_interrupt_available())
    )
    no_completion_panel = ~has_completions & Condition(
        lambda: completion_panel_visible is None or not completion_panel_visible()
    )

    term_program = os.environ.get("TERM_PROGRAM", "").lower()
    swallow_next_control_j = False

    def _history_backward_cursor_to_start(buf: Buffer) -> None:
        """Switch to previous history entry and place cursor at absolute start.

        prompt_toolkit's default `Buffer.history_backward()` moves the cursor to
        the end of the (possibly multi-line) history entry. That makes it hard
        to keep pressing Up to continue cycling history, because subsequent Up
        key presses start moving within the multi-line buffer.
        """

        try:
            before = int(buf.working_index)  # type: ignore[reportUnknownMemberType]
        except Exception:
            before = None

        buf.history_backward()

        try:
            after = int(buf.working_index)  # type: ignore[reportUnknownMemberType]
        except Exception:
            after = None

        if before is not None and after is not None and before == after:
            return

        with contextlib.suppress(Exception):
            buf.cursor_position = 0  # type: ignore[reportUnknownMemberType]

    def _history_forward_cursor_to_end(buf: Buffer) -> None:
        """Switch to next history entry and place cursor at absolute end.

        prompt_toolkit's default `Buffer.history_forward()` moves the cursor to
        the end of the *first* line. For our multiline REPL, it's more useful to
        land at the end so that pressing Down keeps cycling through history.
        """

        try:
            before = int(buf.working_index)  # type: ignore[reportUnknownMemberType]
        except Exception:
            before = None

        buf.history_forward()

        try:
            after = int(buf.working_index)  # type: ignore[reportUnknownMemberType]
        except Exception:
            after = None

        if before is not None and after is not None and before == after:
            return

        with contextlib.suppress(Exception):
            text = buf.text  # type: ignore[reportUnknownMemberType]
            buf.cursor_position = len(text)  # type: ignore[reportUnknownMemberType]

    def _dequeue_pending_to_buffer(event: KeyPressEvent) -> bool:
        if dequeue_pending_messages is None:
            return False
        if has_pending_messages is None or not has_pending_messages():
            return False
        buffer = event.current_buffer
        app = event.app

        async def _fill_from_confirmed() -> None:
            # Fill from the Runtime-confirmed pop, not the local mirror: the
            # drain may have already started the queue head as a turn, and a
            # stale mirror would put an already-running message back in the
            # buffer for a duplicate submit. An empty confirm means nothing
            # remains queued for editing.
            messages = await dequeue_pending_messages()
            if not messages:
                return
            text = merge_dequeued_messages(tuple(messages), buffer.text)
            with contextlib.suppress(Exception):
                buffer.text = text  # type: ignore[reportUnknownMemberType]
                buffer.cursor_position = len(text)  # type: ignore[reportUnknownMemberType]
            if mark_dequeued_messages_for_edit is not None:
                mark_dequeued_messages_for_edit(text)
            with contextlib.suppress(Exception):
                app.invalidate()  # type: ignore[reportUnknownMemberType]

        app.create_background_task(_fill_from_confirmed())
        return True

    def _is_bash_mode_text(text: str) -> bool:
        return text.startswith(("!", "！"))

    def _data_requests_newline(data: str) -> bool:
        """Return True when incoming key data should insert a newline.

        Different terminals and editor-integrated terminals can emit different
        sequences for shift-enter. We treat these as "insert newline"
        instead of "submit".
        """

        if not data:
            return False

        # Pure LF or LF-prefixed sequences (e.g. when modifiers are encoded).
        if data == "\n" or (ord(data[0]) == 10 and len(data) > 1):
            return True

        # Known escape sequences observed in some terminals.
        if data in {
            "\x1b[13;2~",  # shift-enter (some terminals)
            "\x1b[27;2;13~",  # shift-enter (xterm "CSI 27" modified keys)
            "\\\r",  # Backslash+Enter sentinel (some editor terminals)
        }:
            return True

        return bool(re.fullmatch(r"\x1b\[13;2(?::[12])?u", data))

    def _insert_newline(event: KeyPressEvent, *, strip_trailing_backslash: bool = False) -> None:
        buf = event.current_buffer
        if strip_trailing_backslash:
            try:
                doc = buf.document  # type: ignore[reportUnknownMemberType]
                if doc.text_before_cursor.endswith("\\"):  # type: ignore[reportUnknownMemberType]
                    buf.delete_before_cursor()  # type: ignore[reportUnknownMemberType]
            except Exception:
                pass

        with contextlib.suppress(Exception):
            buf.insert_text("\n")  # type: ignore[reportUnknownMemberType]
        with contextlib.suppress(Exception):
            event.app.invalidate()  # type: ignore[reportUnknownMemberType]

    def _can_move_cursor_visually_within_wrapped_line(delta_visible_y: int) -> bool:
        """Return True when Up/Down should move within a wrapped visual line.

        prompt_toolkit's default Up/Down behavior operates on logical lines
        (split by '\n'). When a single logical line wraps across terminal
        rows, pressing Up/Down should move within those wrapped rows instead of
        triggering history navigation.

        We only intercept when the cursor can move to an adjacent *visible*
        line that maps to the same input line.
        """

        try:
            app = get_app()
            window = app.layout.current_window
            ri = window.render_info
            if ri is None:
                return False

            current_visible_y = int(ri.cursor_position.y)
            target_visible_y = current_visible_y + delta_visible_y
            if target_visible_y < 0:
                return False

            current_input_line = ri.visible_line_to_input_line.get(current_visible_y)
            target_input_line = ri.visible_line_to_input_line.get(target_visible_y)
            return current_input_line is not None and current_input_line == target_input_line
        except Exception:
            return False

    def _current_cursor_row() -> int:
        try:
            doc = get_app().current_buffer.document
            return int(doc.cursor_position_row)
        except Exception:
            return 0

    def _current_line_count() -> int:
        try:
            doc = get_app().current_buffer.document
            return int(doc.line_count)
        except Exception:
            return 1

    def _move_cursor_visually_within_wrapped_line(event: KeyPressEvent, *, delta_visible_y: int) -> None:
        """Move the cursor Up/Down by one wrapped screen row, keeping column."""

        buf = event.current_buffer
        try:
            window = event.app.layout.current_window
            ri = window.render_info
            if ri is None:
                return

            rowcol_to_yx = getattr(ri, "_rowcol_to_yx", None)
            x_offset = getattr(ri, "_x_offset", None)
            y_offset = getattr(ri, "_y_offset", None)
            if not isinstance(rowcol_to_yx, dict) or not isinstance(x_offset, int) or not isinstance(y_offset, int):
                return
            rowcol_to_yx_typed = cast(dict[tuple[int, int], tuple[int, int]], rowcol_to_yx)

            current_visible_y = int(ri.cursor_position.y)
            target_visible_y = current_visible_y + delta_visible_y
            mapping = ri.visible_line_to_row_col
            if current_visible_y not in mapping or target_visible_y not in mapping:
                return

            current_row, _ = mapping[current_visible_y]
            target_row, _ = mapping[target_visible_y]

            # Only handle wrapped rows within the same input line.
            if current_row != target_row:
                return

            current_abs_y = y_offset + current_visible_y
            target_abs_y = y_offset + target_visible_y
            cursor_abs_x = x_offset + int(ri.cursor_position.x)

            def _segment_start_abs_x(row: int, abs_y: int) -> int | None:
                xs: list[int] = []
                for (r, _col), (y, x) in rowcol_to_yx_typed.items():
                    if r == row and y == abs_y:
                        xs.append(x)
                return min(xs) if xs else None

            current_start_x = _segment_start_abs_x(current_row, current_abs_y)
            target_start_x = _segment_start_abs_x(target_row, target_abs_y)
            if current_start_x is None or target_start_x is None:
                return

            offset_in_segment_cells = max(0, cursor_abs_x - current_start_x)
            desired_abs_x = target_start_x + offset_in_segment_cells

            candidates: list[tuple[int, int]] = []
            for (r, col), (y, x) in rowcol_to_yx_typed.items():
                if r == target_row and y == target_abs_y:
                    candidates.append((col, x))
            if not candidates:
                return

            # Pick the closest column at/before the desired X. If the desired
            # position is before the first character, snap to the first.
            candidates.sort(key=lambda t: t[1])
            chosen_display_col = candidates[0][0]
            for col, x in candidates:
                if x <= desired_abs_x:
                    chosen_display_col = col
                else:
                    break

            control = event.app.layout.current_control
            get_processed_line = getattr(control, "_last_get_processed_line", None)
            target_source_col = chosen_display_col
            if callable(get_processed_line):
                processed_line = get_processed_line(target_row)
                display_to_source = getattr(processed_line, "display_to_source", None)
                if callable(display_to_source):
                    display_to_source_fn = cast(Callable[[int], int], display_to_source)
                    target_source_col = display_to_source_fn(chosen_display_col)

            doc = buf.document  # type: ignore[reportUnknownMemberType]
            if 0 <= target_row < len(doc.lines):
                current_col = doc.cursor_position_col if doc.cursor_position_row == target_row else -1
                target_source_col = snap_out_of_folded_marker(
                    doc.lines[target_row],
                    current_col,
                    target_source_col,
                    delta_visible_y=delta_visible_y,
                )
            new_index = doc.translate_row_col_to_index(target_row, target_source_col)  # type: ignore[reportUnknownMemberType]
            buf.cursor_position = new_index  # type: ignore[reportUnknownMemberType]
            event.app.invalidate()  # type: ignore[reportUnknownMemberType]
        except Exception:
            return

    def _select_first_completion_if_needed(buf: Buffer) -> None:
        """Ensure the completion menu has an active selection.

        prompt_toolkit's default behavior keeps `complete_index=None` until the
        user explicitly selects an item. We want the first item to be selected
        by default, without modifying the buffer text.
        """
        state = buf.complete_state
        if state is None or not state.completions:
            return
        if state.complete_index is None:
            state.complete_index = 0

    def _cycle_completion(buf: Buffer, *, delta: int) -> None:
        state = buf.complete_state
        if state is None or not state.completions:
            return

        _select_first_completion_if_needed(buf)
        idx = state.complete_index or 0
        state.complete_index = (idx + delta) % len(state.completions)

    def _accept_current_completion(buf: Buffer) -> bool:
        completion = _selected_completion(buf)
        if completion is None:
            return False
        # The prompt refreshes completions on text changes; a directory token
        # stays active because accepting it inserts no trailing whitespace.
        state = buf.complete_state
        if completion.text.startswith('@"') and state is not None:
            doc = state.original_document
            before, after = doc.text_before_cursor, doc.text_after_cursor
            token = AT_TOKEN_PATTERN.search(before)
            if token and token["frag"].startswith('"') and not token["frag"][1:].endswith('"'):
                after = after.removeprefix('"')
            inserted = before[: len(before) + completion.start_position] + completion.text
            # Keep the caret inside the closing quote for further path edits.
            cursor = len(inserted) - int(completion.text.endswith('/"'))
            buf.complete_state = None
            buf.set_document(Document(inserted + after, cursor_position=cursor))
        elif completion.text.startswith("/") and state is not None:
            doc = state.original_document
            before, after = doc.text_before_cursor, doc.text_after_cursor
            # Replace the remainder of the current command/skill token after the caret.
            suffix_match = re.match(r"[^\s/]+", after)
            if suffix_match:
                after = after[suffix_match.end() :]
            inserted = before[: len(before) + completion.start_position] + completion.text
            if inserted.endswith(" ") and after.startswith(" "):
                after = after[1:]
            buf.complete_state = None
            buf.set_document(Document(inserted + after, cursor_position=len(inserted)))
        else:
            buf.apply_completion(completion)
        return True

    @kb.add("c-v", filter=enabled)
    def _(event: KeyPressEvent) -> None:
        """Paste image from clipboard as an `[image ...]` marker."""
        marker = capture_clipboard_tag()
        if marker:
            with contextlib.suppress(Exception):
                event.current_buffer.insert_text(marker)  # pyright: ignore[reportUnknownMemberType]
        elif show_toast is not None:
            show_toast("No image in clipboard")

    if on_color_scheme_change is not None:

        @kb.add(Keys.Ignore)
        def _(event: KeyPressEvent) -> None:
            """Turn mode-2031 color-scheme reports into theme switches.

            All other ``Keys.Ignore`` presses (e.g. CSI-u key releases) keep
            prompt_toolkit's default no-op behavior.
            """
            from klaude_code.tui.input.color_scheme import theme_from_key_data

            data = getattr(event, "data", "")
            theme = theme_from_key_data(data) if isinstance(data, str) else None
            if theme is not None and on_color_scheme_change is not None:
                with contextlib.suppress(Exception):
                    on_color_scheme_change(theme)

    @kb.add(Keys.BracketedPaste, filter=enabled)
    def _(event: KeyPressEvent) -> None:
        """Handle bracketed paste.

        - Large pastes are saved to a temporary file and folded into a marker.
        - Otherwise, try to convert dropped file URLs/paths into @ tokens or `[image ...]` markers.
        """

        data = getattr(event, "data", "")
        if not isinstance(data, str) or not data:
            return

        # Normalize line endings and tabs.
        # Browsers and some editors put \r\n on the clipboard; without
        # normalization, \r renders as ^M and \t renders as ^I in the
        # prompt_toolkit buffer.
        data = data.replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")

        marker: str | None = None
        with contextlib.suppress(OSError):
            marker = store_paste(data, paste_dir)

        if marker is not None:
            data = marker + " "
        else:
            # Bash mode sends the line to a shell verbatim, so a pasted path
            # must stay a path there instead of becoming an @ token.
            existing_text = ""
            with contextlib.suppress(Exception):
                existing_text = event.current_buffer.text  # type: ignore[reportUnknownMemberType]

            converted = convert_dropped_text(
                data,
                cwd=active_work_dir(),
                allow_path_lists=not _is_bash_mode_text(existing_text),
            )
            if converted != data and converted and not converted.endswith((" ", "\t", "\n")):
                converted += " "
            data = converted

        buf = event.current_buffer
        try:
            if buf.selection_state:  # type: ignore[reportUnknownMemberType]
                buf.cut_selection()  # type: ignore[reportUnknownMemberType]
        except Exception:
            pass

        with contextlib.suppress(Exception):
            buf.insert_text(data)  # type: ignore[reportUnknownMemberType]

    @kb.add("escape", "enter", filter=enabled & ~is_searching)
    def _(event: KeyPressEvent) -> None:
        """Submit a follow-up through the normal input validation flow."""

        _submit(event, follow_up=True)

    @kb.add("escape", "[", "1", "3", ";", "2", "~", filter=enabled)
    def _(event: KeyPressEvent) -> None:
        """shift-enter sequence used by some terminals inserts a newline."""

        _insert_newline(event)

    _has_suggestion = Condition(
        lambda: get_prompt_suggestion is not None
        and bool(get_prompt_suggestion())
        and not (is_agent_running is not None and is_agent_running())
        and not get_app().current_buffer.text
    )

    if get_prompt_suggestion is not None:

        @kb.add("enter", filter=enabled & ~is_searching & _has_suggestion, eager=True)
        @kb.add("escape", "enter", filter=enabled & ~is_searching & _has_suggestion, eager=True)
        @kb.add("tab", filter=enabled & ~has_completions & _has_suggestion, eager=True)
        def _(event: KeyPressEvent) -> None:
            """Fill the empty buffer, keeping the suggestion until submission."""
            suggestion = get_prompt_suggestion()
            if not suggestion:
                return
            buf = event.current_buffer
            with contextlib.suppress(Exception):
                buf.text = suggestion  # type: ignore[reportUnknownMemberType]
                buf.cursor_position = len(suggestion)  # type: ignore[reportUnknownMemberType]
            with contextlib.suppress(Exception):
                event.app.invalidate()  # type: ignore[reportUnknownMemberType]

    @kb.add("tab", filter=enabled & ~has_completions & agent_running, eager=True)
    def _(event: KeyPressEvent) -> None:
        """Switch running input between queued steering and `/btw` mode."""
        buf = event.current_buffer
        prefix = "/btw "
        text = buf.text
        cursor_position = buf.cursor_position
        if text.startswith(prefix):
            buf.text = text[len(prefix) :]
            buf.cursor_position = max(0, cursor_position - len(prefix))
        else:
            buf.text = prefix + text
            buf.cursor_position = cursor_position + len(prefix)
        event.app.invalidate()  # type: ignore[reportUnknownMemberType]

    @kb.add("enter", filter=enabled & ~is_searching)
    def _submit(event: KeyPressEvent, *, follow_up: bool = False) -> None:
        nonlocal swallow_next_control_j

        buf = event.current_buffer
        doc = buf.document

        # Normalize a leading full-width exclamation mark to ASCII so that:
        # - UI echo shows `!cmd` consistently
        # - history stores `!cmd` (not `！cmd`)
        # - bash-mode detection is stable
        try:
            current_text = buf.text  # type: ignore[reportUnknownMemberType]
            cursor_pos = int(buf.cursor_position)  # type: ignore[reportUnknownMemberType]
        except Exception:
            current_text = ""
            cursor_pos = 0

        if current_text.startswith("！"):
            normalized = "!" + current_text[1:]
            if normalized != current_text:
                with contextlib.suppress(Exception):
                    buf.text = normalized  # type: ignore[reportUnknownMemberType]
                    buf.cursor_position = min(cursor_pos, len(normalized))  # type: ignore[reportUnknownMemberType]
                current_text = normalized

        # Bash mode: if there is no command after `!` (ignoring only space/tab),
        # ignore Enter but keep the input text as-is.
        if _is_bash_mode_text(current_text):
            after_bang = current_text[1:]
            command = after_bang.lstrip(" \t")
            if command == "":
                return

        data = getattr(event, "data", "")
        follow_up = follow_up or data == "\x1b\r"
        if isinstance(data, str) and _data_requests_newline(data):
            _insert_newline(event)
            return

        # VS Code-family terminals often implement shift-enter via a "\\" sentinel
        # before Enter. Only enable this heuristic under TERM_PROGRAM=vscode.
        if term_program == "vscode" and not follow_up:
            try:
                if doc.text_before_cursor.endswith("\\"):  # type: ignore[reportUnknownMemberType]
                    swallow_next_control_j = True
                    _insert_newline(event, strip_trailing_backslash=True)
                    return
            except (AttributeError, TypeError):
                pass

        if not _is_bash_mode_text(current_text):
            submit_completion = not follow_up and completion_submits_on_enter(buf)
            if _accept_current_completion(buf):
                if not submit_completion:
                    return
                buf.text = buf.text.strip()

        # Convert any remaining file:// drops that bypassed bracketed paste.
        # Paste markers are NOT expanded here -- iter_inputs() handles expansion
        # so that large pastes can be saved to session files.
        try:
            current_text = buf.text  # type: ignore[reportUnknownMemberType]
        except Exception:
            current_text = ""
        prepared = convert_dropped_text(current_text, cwd=active_work_dir())
        if prepared != current_text:
            with contextlib.suppress(Exception):
                buf.text = prepared  # type: ignore[reportUnknownMemberType]
                buf.cursor_position = len(prepared)  # type: ignore[reportUnknownMemberType]

        # If the entire buffer is whitespace-only, insert a newline rather than submitting.
        if len(buf.text.strip()) == 0:
            buf.insert_text("\n")
            return

        # No need to persist manifest anymore - iter_inputs will handle image extraction
        if set_follow_up_submission is not None:
            set_follow_up_submission(follow_up)
        try:
            buf.validate_and_handle()
        finally:
            if set_follow_up_submission is not None:
                set_follow_up_submission(False)

    @kb.add("tab", filter=enabled & has_completions)
    def _(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        if _accept_current_completion(buf):
            event.app.invalidate()  # type: ignore[reportUnknownMemberType]

    @kb.add("down", filter=enabled & has_completions)
    def _(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        _cycle_completion(buf, delta=1)
        event.app.invalidate()  # type: ignore[reportUnknownMemberType]

    @kb.add("up", filter=enabled & has_completions)
    def _(event: KeyPressEvent) -> None:
        buf = event.current_buffer
        _cycle_completion(buf, delta=-1)
        event.app.invalidate()  # type: ignore[reportUnknownMemberType]

    @kb.add(
        "up",
        filter=enabled
        & ~has_completions
        & Condition(lambda: _can_move_cursor_visually_within_wrapped_line(delta_visible_y=-1)),
        eager=True,
    )
    def _(event: KeyPressEvent) -> None:
        _move_cursor_visually_within_wrapped_line(event, delta_visible_y=-1)

    @kb.add(
        "down",
        filter=enabled
        & ~has_completions
        & Condition(lambda: _can_move_cursor_visually_within_wrapped_line(delta_visible_y=1)),
        eager=True,
    )
    def _(event: KeyPressEvent) -> None:
        _move_cursor_visually_within_wrapped_line(event, delta_visible_y=1)

    @kb.add(
        "up",
        filter=enabled
        & ~has_completions
        & ~is_searching
        & has_no_text
        & Condition(lambda: has_pending_messages is not None and has_pending_messages()),
        eager=True,
    )
    def _(event: KeyPressEvent) -> None:
        """Empty input + queued messages: restore the whole queue for editing."""
        if not _dequeue_pending_to_buffer(event):
            _history_backward_cursor_to_start(event.current_buffer)

    @kb.add(
        "up",
        filter=enabled
        & ~has_completions
        & ~is_searching
        & (has_text | Condition(lambda: has_pending_messages is None or not has_pending_messages()))
        & Condition(lambda: not _can_move_cursor_visually_within_wrapped_line(delta_visible_y=-1))
        & Condition(lambda: _current_cursor_row() == 0),
        eager=True,
    )
    def _(event: KeyPressEvent) -> None:
        """Up on first logical line: switch history and keep caret at start."""
        _history_backward_cursor_to_start(event.current_buffer)

    @kb.add(
        "down",
        filter=enabled
        & ~has_completions
        & ~is_searching
        & Condition(lambda: not _can_move_cursor_visually_within_wrapped_line(delta_visible_y=1))
        & Condition(lambda: _current_cursor_row() >= (_current_line_count() - 1)),
        eager=True,
    )
    def _(event: KeyPressEvent) -> None:
        """Down on last logical line: switch history and keep caret at end."""
        _history_forward_cursor_to_end(event.current_buffer)

    @kb.add("c-j", filter=enabled)
    def _(event: KeyPressEvent) -> None:
        nonlocal swallow_next_control_j
        if swallow_next_control_j:
            swallow_next_control_j = False
            return

        event.current_buffer.insert_text("\n")

    @kb.add("c-u", filter=enabled, eager=True)
    def _(event: KeyPressEvent) -> None:
        """Delete from the cursor to the start of the current logical line."""
        line_before_cursor = event.current_buffer.document.current_line_before_cursor
        event.current_buffer.delete_before_cursor(count=len(line_before_cursor))

    def _clear_input(buf: Buffer) -> None:
        if buf.text:
            buf.save_to_undo_stack()
            buf.set_document(Document(""))
            if show_toast is not None:
                show_toast("Cleared input · ctrl-_ to undo")

    @kb.add("c-x", filter=enabled, eager=True, save_before=lambda _: False)
    def _(event: KeyPressEvent) -> None:
        _clear_input(event.current_buffer)

    # Some IME/terminal combinations occasionally emit spurious forward-delete
    # keypresses (e.g. ctrl-d) while composing/switching input methods.
    # In our REPL, ctrl-d is primarily useful for EOF on an empty buffer;
    # forward-delete is not essential, and accidental deletes are very disruptive.
    @kb.add("c-d", filter=enabled & has_text, eager=True)
    def _(event: KeyPressEvent) -> None:
        del event
        return

    @kb.add("delete", filter=enabled & has_text, eager=True)
    def _(event: KeyPressEvent) -> None:
        del event
        return

    @kb.add("backspace", filter=enabled)
    def _(event: KeyPressEvent) -> None:
        """Delete the selection or the character before the cursor."""
        buf = event.current_buffer
        # Handle selection: cut selection if present, otherwise delete one character
        if buf.selection_state:  # type: ignore[reportUnknownMemberType]
            buf.cut_selection()  # type: ignore[reportUnknownMemberType]
        else:
            before = buf.document.text_before_cursor
            if before.endswith("]"):
                for pattern in (PASTE_MARKER_RE, IMAGE_MARKER_RE):
                    for match in pattern.finditer(before):
                        if match.end() == len(before):
                            buf.save_to_undo_stack()
                            buf.delete_before_cursor(len(match[0]))
                            return
            buf.delete_before_cursor()

    @kb.add("left", filter=enabled)
    def _(event: KeyPressEvent) -> None:
        """Support wrapping to previous line when pressing left at column 0."""
        buf = event.current_buffer
        try:
            doc = buf.document  # type: ignore[reportUnknownMemberType]
            row = doc.cursor_position_row
            col = doc.cursor_position_col

            # At the beginning of a non-first line: jump to previous line end.
            if col == 0 and row > 0:
                lines = doc.lines
                prev_row = row - 1
                if 0 <= prev_row < len(lines):
                    prev_line = lines[prev_row]
                    new_index = doc.translate_row_col_to_index(prev_row, len(prev_line))  # type: ignore[reportUnknownMemberType]
                    buf.cursor_position = new_index  # type: ignore[reportUnknownMemberType]
                return

            # Default behavior: move one character left when possible.
            if doc.cursor_position > 0:  # type: ignore[reportUnknownMemberType]
                buf.cursor_left()  # type: ignore[reportUnknownMemberType]
        except (AttributeError, IndexError, TypeError):
            pass

    @kb.add("right", filter=enabled)
    def _(event: KeyPressEvent) -> None:
        """Support wrapping to next line when pressing right at line end."""
        buf = event.current_buffer
        try:
            doc = buf.document  # type: ignore[reportUnknownMemberType]
            row = doc.cursor_position_row
            col = doc.cursor_position_col
            lines = doc.lines

            current_line = lines[row] if 0 <= row < len(lines) else ""
            at_line_end = col >= len(current_line)
            is_last_line = row >= len(lines) - 1 if lines else True

            # At end of a non-last line: jump to next line start.
            if at_line_end and not is_last_line:
                next_row = row + 1
                new_index = doc.translate_row_col_to_index(next_row, 0)  # type: ignore[reportUnknownMemberType]
                buf.cursor_position = new_index  # type: ignore[reportUnknownMemberType]
                return

            # Default behavior: move one character right when possible.
            if doc.cursor_position < len(doc.text):  # type: ignore[reportUnknownMemberType]
                buf.cursor_right()  # type: ignore[reportUnknownMemberType]
        except (AttributeError, IndexError, TypeError):
            pass

    @kb.add("c-l", filter=enabled, eager=True)
    def _(event: KeyPressEvent) -> None:
        del event
        if open_model_picker is not None:
            with contextlib.suppress(Exception):
                open_model_picker()

    if cycle_effort is not None:

        @kb.add("s-tab", filter=enabled & ~has_completions & ~is_searching, eager=True)
        def _(event: KeyPressEvent) -> None:
            del event
            with contextlib.suppress(Exception):
                cycle_effort()

    @kb.add("c-o", filter=enabled, eager=True)
    def _(event: KeyPressEvent) -> None:
        del event
        if request_toggle_transcript is not None:
            request_toggle_transcript()

    @kb.add("c-t", filter=enabled, eager=True)
    def _(event: KeyPressEvent) -> None:
        """Fold or expand file diffs, independently of ctrl-o."""
        del event
        if request_toggle_diffs is not None:
            request_toggle_diffs()

    @kb.add("escape", "up", filter=enabled & ~has_completions)
    def _(event: KeyPressEvent) -> None:
        """option-up restores all queued messages for editing, or falls back to history."""
        if _dequeue_pending_to_buffer(event):
            return
        _history_backward_cursor_to_start(event.current_buffer)

    @kb.add("escape", "down", filter=enabled & ~has_completions)
    def _(event: KeyPressEvent) -> None:
        """option-down switches to next history entry."""
        _history_forward_cursor_to_end(event.current_buffer)

    @kb.add("c-c", filter=enabled & can_interrupt, eager=True)
    def _(event: KeyPressEvent) -> None:
        """ctrl-c interrupts the currently running agent task while prompt_toolkit owns stdin."""
        del event
        if request_interrupt is not None:
            request_interrupt()

    @kb.add("c-c", filter=enabled & ~can_interrupt & ~is_searching, eager=True, save_before=lambda _: False)
    def _(event: KeyPressEvent) -> None:
        if event.current_buffer.text:
            _clear_input(event.current_buffer)
        elif confirm_idle_exit is not None:
            confirm_idle_exit(event)

    @kb.add("escape", filter=enabled & ~has_completions & can_interrupt)
    def _(event: KeyPressEvent) -> None:
        """Escape interrupts the currently running agent task."""
        del event
        if request_interrupt is not None:
            request_interrupt()

    if confirm_idle_rewind is not None:
        idle_rewind_filter = (
            enabled & no_completion_panel & ~is_searching & has_no_text & ~agent_running & ~can_interrupt
        )

        @kb.add("escape", filter=idle_rewind_filter)
        def _rewind(event: KeyPressEvent) -> None:
            # Never treat the Escape prefix of an Alt+<key> burst as a standalone Escape.
            if any(kp.key != Keys.Escape for kp in event.key_processor.input_queue):
                return
            confirm_idle_rewind(False)

        @kb.add("escape", "escape", filter=idle_rewind_filter)
        def _rewind_double(_event: KeyPressEvent) -> None:
            # Rapid double-Esc within timeoutlen triggers /rewind directly instead of
            # being swallowed by the ("escape", Keys.Any) Alt-chord guard.
            confirm_idle_rewind(True)

        # Consume unbound Alt+<key> chords while idle and empty so their leading Escape
        # cannot confirm a pending double-Esc rewind. Explicit bindings (Alt+Enter,
        # Alt+Up, Alt+Down, Shift+Enter CSI sequences, and rapid Esc+Esc) are more
        # specific and continue to win.
        def _ignore_alt_chord(_event: KeyPressEvent) -> None:
            return

        kb.add("escape", Keys.Any, filter=idle_rewind_filter)(_ignore_alt_chord)

    if open_external_editor is not None:

        @kb.add("c-g", filter=enabled & ~is_searching, eager=True)
        def _editor(_event: KeyPressEvent) -> None:
            open_external_editor()

    if open_history_picker is not None:

        @kb.add("c-r", filter=enabled & ~is_searching, eager=True)
        def _history(_event: KeyPressEvent) -> None:
            open_history_picker()

    if open_shortcut_help is not None:

        @kb.add("?", filter=enabled & no_completion_panel & has_no_text & ~is_searching, eager=True)
        def _shortcut_help(_event: KeyPressEvent) -> None:
            open_shortcut_help()

    return kb


def merge_dequeued_messages(messages: tuple[str, ...], current_text: str) -> str:
    parts = [message for message in messages if message]
    if current_text:
        parts.append(current_text)
    return "\n\n".join(parts)


def split_queued_message_edit_text(text: str) -> tuple[str, ...]:
    if not _QUEUED_MESSAGE_SEPARATOR_RE.search(text):
        return (text,)
    return tuple(part.strip("\n") for part in _QUEUED_MESSAGE_SEPARATOR_RE.split(text) if part.strip())


def has_explicit_queued_message_separator(text: str) -> bool:
    return bool(_EXPLICIT_QUEUED_MESSAGE_SEPARATOR_RE.search(text))
