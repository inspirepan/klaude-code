"""Regression tests for all independent code review findings on the 8-item TUI UX upgrade."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input.defaults import create_pipe_input
from prompt_toolkit.key_binding.key_processor import KeyPress
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.containers import Window
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.layout import Layout
from prompt_toolkit.layout.processors import TransformationInput
from prompt_toolkit.output import DummyOutput, Output

from klaude_code.protocol import op
from klaude_code.protocol.message import UserInputPayload
from klaude_code.session.session import Session
from klaude_code.tui.command import dispatch_command
from klaude_code.tui.input.completers import _AtFilesCompleter, _SearchableCompletion
from klaude_code.tui.input.draft_store import SessionDraftStore
from klaude_code.tui.input.flicker_safe_stdout import (
    FlickerSafeStdoutProxy,
    suspend_flicker_safe_stdout,
    write_scrollback_bulk,
)
from klaude_code.tui.input.input_highlighter import (
    InputHighlightProcessor,
    fold_input_markers,
    snap_out_of_folded_marker,
)
from klaude_code.tui.input.key_bindings import create_key_bindings
from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput, _UserCtrlDExit
from klaude_code.tui.terminal.selector import SelectItem, SelectOverlay


def test_stale_submission_during_session_switch_saved_as_old_session_draft(tmp_path: Path) -> None:
    store = SessionDraftStore(base_dir=tmp_path)
    prompt = PromptToolkitInput(draft_store=store)
    prompt.set_active_session("session-a")
    prompt._prompt_active = True
    buf = prompt._session.default_buffer
    buf.text = "keep in session a"

    # User submits right before /fork-session switches to session-b; prompt_toolkit's
    # Buffer.validate_and_handle() resets the buffer immediately after accept_handler returns False.
    assert prompt._accept_input(buf) is False
    buf.reset()
    assert not prompt._submitted_inputs.empty()

    prompt.set_active_session("session-b")

    # Queued submission for session-a was drained and preserved as session-a's draft.
    assert prompt._submitted_inputs.empty()
    assert store.load("session-a") == "keep in session a"
    assert store.load("session-b") is None

    # Submitting one message and then typing an unsent draft before switching preserves both in order.
    buf.text = "submitted in b"
    assert prompt._accept_input(buf) is False
    buf.reset()
    buf.text = "unsent in b"
    prompt.set_active_session("session-c")
    assert prompt._submitted_inputs.empty()
    assert store.load("session-b") == "submitted in b\n\nunsent in b"
    assert store.load("session-c") is None


def test_alt_chords_after_idle_escape_do_not_trigger_rewind() -> None:
    async def run() -> None:
        prompt = PromptToolkitInput()
        prompt.set_active_session("main")
        kp = prompt._session.app.key_processor
        flush_wait = (prompt._session.app.timeoutlen or 0.05) + 0.03

        with set_app(prompt._session.app):
            for chord in (
                [KeyPress(Keys.Escape, "\x1b"), KeyPress("x", "x")],
                [KeyPress(Keys.Escape, "\x1b"), KeyPress("X", "X")],
                [KeyPress(Keys.Escape, "\x1b"), KeyPress("?", "?")],
                [KeyPress(Keys.Escape, "\x1b"), KeyPress(Keys.Delete, "\x1b[3~")],
            ):
                # Arm first standalone Escape, wait for timeoutlen flush, then feed an Alt chord.
                kp.feed(KeyPress(Keys.Escape, "\x1b"))
                kp.process_keys()
                await asyncio.sleep(flush_wait)
                assert prompt._idle_rewind_deadline is not None

                kp.feed_multiple(chord)
                kp.process_keys()
                assert prompt._submitted_inputs.empty()
                assert prompt._idle_rewind_deadline is None
                assert prompt._session.default_buffer.text == ""
                assert not prompt._is_picker_open()

            # Two spaced standalone Escapes trigger /rewind.
            kp.feed(KeyPress(Keys.Escape, "\x1b"))
            kp.process_keys()
            await asyncio.sleep(flush_wait)
            assert prompt._idle_rewind_deadline is not None
            kp.feed(KeyPress(Keys.Escape, "\x1b"))
            kp.process_keys()
            await asyncio.sleep(flush_wait)
            item = prompt._submitted_inputs.get_nowait()
            assert item is not None and not isinstance(item, BaseException)
            assert item.payload.text == "/rewind"

            # Rapid double-Esc within timeoutlen also triggers /rewind immediately.
            kp.feed_multiple([KeyPress(Keys.Escape, "\x1b"), KeyPress(Keys.Escape, "\x1b")])
            kp.process_keys()
            item2 = prompt._submitted_inputs.get_nowait()
            assert item2 is not None and not isinstance(item2, BaseException)
            assert item2.payload.text == "/rewind"

            # Shift+Enter CSI sequence on empty buffer still inserts a newline.
            shift_enter = [KeyPress(Keys.Escape, "\x1b")] + [KeyPress(ch, ch) for ch in "[13;2~"]
            kp.feed_multiple(shift_enter)
            kp.process_keys()
            assert prompt._session.default_buffer.text == "\n"

    asyncio.run(run())


def test_unclosed_markers_stay_linear_time_under_huge_input() -> None:
    huge = "[paste #1: " * 8000  # ~88 KB with zero closing brackets
    processor = InputHighlightProcessor()
    doc = Document(huge, cursor_position=0)
    ti = TransformationInput(
        buffer_control=BufferControl(),
        document=doc,
        lineno=0,
        source_to_display=lambda i: i,
        fragments=[("", huge)],
        width=80,
        height=1,
    )

    t0 = time.monotonic()
    folded = fold_input_markers(huge, cursor=0)
    transformed = processor.apply_transformation(ti)
    elapsed = time.monotonic() - t0

    assert folded == huge
    assert transformed.fragments
    assert elapsed < 0.25


def test_suspend_flicker_safe_stdout_buffers_scrollback_until_editor_exits() -> None:
    async def run() -> None:
        written: list[str] = []
        proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.01, raw=True)

        class FakeOutput:
            def enable_autowrap(self) -> None:
                pass

            def write_raw(self, data: str) -> None:
                written.append(data)

            def write(self, data: str) -> None:
                written.append(data)

            def flush(self) -> None:
                pass

            def get_size(self) -> SimpleNamespace:
                return SimpleNamespace(rows=24, columns=80)

        proxy._output = cast("Output", FakeOutput())
        old_stdout = sys.stdout
        sys.stdout = proxy  # type: ignore[assignment]
        try:
            async with suspend_flicker_safe_stdout():
                proxy._write_and_flush(asyncio.get_running_loop(), "agent-during-editor\n")
                bulk_task = asyncio.create_task(write_scrollback_bulk("bulk-during-editor\n"))
                await asyncio.sleep(0.03)
                assert written == []
                assert not bulk_task.done()

            await asyncio.wait_for(bulk_task, timeout=1.0)
            await proxy.wait_for_pending_writes(timeout=1.0)
            combined = "".join(written)
            assert "agent-during-editor\n" in combined
            assert "bulk-during-editor\n" in combined
        finally:
            sys.stdout = old_stdout
            proxy.close()

    asyncio.run(run())


def test_clearing_draft_then_immediate_ctrl_d_clears_persisted_draft(tmp_path: Path) -> None:
    async def run() -> None:
        store = SessionDraftStore(base_dir=tmp_path)
        store.save("main", "stale draft")
        prompt = PromptToolkitInput(draft_store=store, exit_as_input=True)
        prompt.set_active_session("main")

        async def fake_prompt_async(*_args: object, **_kwargs: object) -> str:
            # Simulate restoring the draft, pressing Ctrl-X (clearing buffer), then immediate Ctrl-D.
            prompt._session.default_buffer.set_document(Document(""))
            raise _UserCtrlDExit()

        with patch.object(prompt._session, "prompt_async", side_effect=fake_prompt_async):
            await prompt._run_prompt_loop()

        assert store.load("main") is None

    asyncio.run(run())


def test_vertical_navigation_snaps_out_of_folded_chinese_image_marker() -> None:
    line = "[image /Users/dev/非常长的中文图片路径目录/子目录/screenshot.png] tail text"
    marker_end = line.index("]") + 1
    current_col = marker_end + 2  # cursor after marker on wrapped line 1
    mid_marker = 15  # mapped inside the long folded marker

    snapped_up = snap_out_of_folded_marker(line, current_col, mid_marker, delta_visible_y=-1)
    assert snapped_up == 0

    snapped_down = snap_out_of_folded_marker(line, 0, mid_marker, delta_visible_y=1)
    assert snapped_down == marker_end

    # When cursor is already inside an expanded marker, vertical nav stays unconstrained.
    assert snap_out_of_folded_marker(line, 10, mid_marker, delta_visible_y=-1) == mid_marker


def test_slash_completion_mid_word_and_leading_newline_dispatch() -> None:
    async def run() -> None:
        kb = create_key_bindings(capture_clipboard_tag=lambda: None)
        buf = Buffer(document=Document("/status extra", cursor_position=4))
        completion = _SearchableCompletion(
            text="/status ",
            start_position=-4,
            display=FormattedText([("", "/status")]),
            submit_on_enter=True,
        )
        buf.complete_state = CompletionState(original_document=buf.document, completions=[completion], complete_index=0)

        # Tab mid-word replaces the entire command word instead of leaving "tus".
        with create_pipe_input() as pipe:
            app = Application(
                layout=Layout(Window(BufferControl(buffer=buf))),
                key_bindings=kb,
                input=pipe,
                output=DummyOutput(),
            )
            with set_app(app):
                app.key_processor.feed(KeyPress(Keys.Tab, "\t"))
                app.key_processor.process_keys()
        assert buf.text == "/status extra"
        assert buf.cursor_position == len("/status ")

        # Leading newline before /status dispatches as /status command, not RunAgentOperation.
        class FakeAgent:
            def __init__(self) -> None:
                self.session = Session(work_dir=Path.cwd())
                self.profile = None

        result = await dispatch_command(UserInputPayload(text="\n/status"), FakeAgent(), submission_id="sub-1")
        assert result.operations is not None
        assert len(result.operations) == 1
        assert isinstance(result.operations[0], op.GetSessionStatsOperation)

    asyncio.run(run())


def test_selector_overlay_refuses_to_open_on_five_row_terminal() -> None:
    async def run() -> None:
        prompt = PromptToolkitInput()
        prompt._prompt_active = True
        items = [SelectItem(title=[("class:msg", "choice\n")], value="v1", search_text="choice")]
        tiny_output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=5, columns=80))
        fake_app = SimpleNamespace(
            output=tiny_output,
            layout=SimpleNamespace(current_window=None, focus=lambda _w: None),
            invalidate=lambda: None,
            is_running=True,
            is_done=False,
        )
        overlay = SelectOverlay[str](use_search_filter=True, get_reserved_rows=lambda: 1)
        overlay.set_content(message="Pick:", items=items)
        with patch("klaude_code.tui.terminal.selector.get_app", return_value=fake_app):
            assert overlay.open() is False
            assert overlay.is_open is False

        with (
            patch.object(prompt, "_can_show_overlay", return_value=True),
            patch("klaude_code.tui.terminal.selector.get_app", return_value=fake_app),
        ):
            chosen = await prompt.choose_inline_option(message="Pick:", items=items)
        assert chosen is None
        assert not prompt._is_picker_open()
        assert prompt._toast is not None and "too small" in prompt._toast[1].lower()

    asyncio.run(run())


def test_at_completer_handles_overlong_directory_fragment_without_crashing(tmp_path: Path) -> None:
    completer = _AtFilesCompleter()
    overlong_fragment = ("a" * 1025) + "/"
    doc = Document("@" + overlong_fragment, cursor_position=len(overlong_fragment) + 1)

    results = list(completer.get_completions(doc, CompleteEvent(completion_requested=True)))
    assert results == []

    # Direct Python fallback path must also tolerate ENAMETOOLONG on hinted directory stat.
    py_results, _ = completer._scan_python_paths(tmp_path, overlong_fragment, max_results=20)
    assert py_results == []


def test_sync_show_toast_expires_once_event_loop_renders() -> None:
    prompt = PromptToolkitInput()
    # Called synchronously with no running event loop.
    prompt.show_toast("sync toast", duration_s=0.05)
    assert prompt._toast is not None
    assert prompt._toast_timer is None

    async def run() -> None:
        fake_output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=24, columns=80))
        with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=fake_output)):
            # First render while loop is active arms expiration timer.
            prompt._get_input_footer_fragments()
            assert prompt._toast_timer is not None
            await asyncio.sleep(0.08)
        assert prompt._toast is None

    asyncio.run(run())
