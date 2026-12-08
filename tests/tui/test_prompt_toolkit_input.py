import asyncio
import shlex
import stat
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock, patch

import pytest
from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import create_app_session, set_app
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, DummyCompleter
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import FormattedText, StyleAndTextTuples, to_formatted_text
from prompt_toolkit.input import DummyInput, PipeInput, create_pipe_input
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import to_dimension
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.processors import TransformationInput
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from klaude_code.protocol import message, op
from klaude_code.protocol.message import ImageFilePart, UserInputPayload
from klaude_code.protocol.model_catalog import ModelCatalog, ModelCatalogEntry
from klaude_code.session.session import Session
from klaude_code.tui.client.base import SessionInfoSnapshot
from klaude_code.tui.command import dispatch_command, get_command_info_list
from klaude_code.tui.commands import DynamicSeparatorText, PromptStatusLine, SpinnerStatusLine
from klaude_code.tui.components.user_input import USER_MESSAGE_MARK
from klaude_code.tui.input.completers import _SearchableCompletion
from klaude_code.tui.input.draft_store import SessionDraftStore
from klaude_code.tui.input.key_bindings import merge_dequeued_messages, split_queued_message_edit_text
from klaude_code.tui.input.paste import expand_paste_markers, store_paste
from klaude_code.tui.input.prompt_status_bar import PromptBottomBar
from klaude_code.tui.input.prompt_toolkit import (
    PromptToolkitInput,
    _BtwPlaceholderProcessor,
    _PasteAwareFileHistory,
    _TrackedThreadedCompleter,
)
from klaude_code.tui.layout import STATUS_SPINNER_FRAMES
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.terminal.selector import SelectItem
from klaude_code.tui.transcript_detail import TranscriptDetail


def _build_input(text: str, *, invalidations: SimpleNamespace | None = None) -> PromptToolkitInput:
    prompt_input: Any = object.__new__(PromptToolkitInput)
    invalidations = invalidations or SimpleNamespace(count=0)

    def invalidate() -> None:
        invalidations.count += 1

    document = Document(text=text, cursor_position=len(text))

    prompt_input._prompt_text = USER_MESSAGE_MARK
    prompt_input._session = SimpleNamespace(
        default_buffer=SimpleNamespace(text=text, document=document, complete_state=None),
        app=SimpleNamespace(invalidate=invalidate, _running_in_terminal_f=None),
    )
    prompt_input._refresh_status = None
    prompt_input._request_interrupt = None
    prompt_input._get_session_info = lambda: SessionInfoSnapshot(
        model_config_name="test-model",
        provider_name="test-provider",
    )
    prompt_input._next_prefill_text = None
    prompt_input._resumed_buffer_text = None
    prompt_input._prompt_suggestion = None
    prompt_input._transcript_detail = None
    prompt_input._toast = None
    prompt_input._toast_timer = None
    prompt_input._idle_exit_deadline = None
    prompt_input._idle_rewind_deadline = None
    prompt_input._idle_shortcut_just_armed = False
    prompt_input._last_completion_panel_completions = ()
    prompt_input._last_completion_panel_selected_index = None
    prompt_input._last_completion_panel_context_key = None
    prompt_input._completion_panel_rows = 0
    prompt_input._empty_completion_document = None
    prompt_input._pending_completion_document = None
    prompt_input._completion_task = None
    prompt_input._completion_panel_snapshot_cache = None
    prompt_input._bottom_bar = PromptBottomBar(invalidate=invalidate)
    prompt_input._queued_edit_active = False
    prompt_input._follow_up_submission = False
    prompt_input._prompt_result_follow_up = False
    prompt_input._agent_running = False
    prompt_input._prompt_active = False
    prompt_input._prompt_pause_waiter = None
    prompt_input._defer_prompt_erase = lambda: None
    prompt_input._external_input_pause_count = 0
    prompt_input._external_input_resume_event = asyncio.Event()
    prompt_input._external_input_resume_event.set()
    prompt_input._model_picker = None
    prompt_input._get_model_catalog = None
    prompt_input._model_catalog_task = None
    prompt_input._exit_requested = False
    prompt_input._task_picker = None
    prompt_input._task_choice = None
    prompt_input._inline_picker = None
    prompt_input._inline_choice = None
    prompt_input._history_picker = None
    prompt_input._shortcut_overlay = None
    prompt_input._resumed_cursor_position = None
    prompt_input._editor_undo_document = None
    prompt_input._external_editor_task = None
    prompt_input._session_id = None
    prompt_input._draft_store = None
    prompt_input._draft_timer = None
    return prompt_input  # type: ignore[return-value]


def _status(text: str) -> PromptStatusLine:
    return PromptStatusLine(text, "status")


def _metadata(text: str) -> PromptStatusLine:
    return PromptStatusLine(text, "metadata")


def test_set_next_prefill_stores_text() -> None:
    prompt_input: Any = _build_input("hello")
    prompt_input._next_prefill_text = None

    prompt_input.set_next_prefill("retry me")

    assert prompt_input._next_prefill_text == "retry me"


def test_next_prefill_is_dropped_when_a_turn_is_already_running() -> None:
    prompt_input: Any = _build_input("")
    prompt_input._agent_running = True
    prompt_input.set_next_prefill("retry me")

    assert prompt_input._take_next_prefill_text() is None
    # Deferring it would resurface the interrupted text on a later prompt.
    assert prompt_input._next_prefill_text is None

    prompt_input._agent_running = False

    assert prompt_input._take_next_prefill_text() is None


def test_next_prefill_is_dropped_when_user_already_typed() -> None:
    prompt_input: Any = _build_input("my own draft")
    prompt_input._prompt_active = True

    prompt_input.set_next_prefill("interrupted message")

    assert prompt_input._next_prefill_text is None
    assert prompt_input._take_next_prefill_text() is None


def test_next_prefill_applies_to_idle_empty_prompt() -> None:
    prompt_input: Any = _build_input("")

    prompt_input.set_next_prefill("retry me")

    assert prompt_input._take_next_prefill_text() == "retry me"
    assert prompt_input._next_prefill_text is None


def test_has_input_text_reports_the_live_buffer() -> None:
    prompt_input: Any = _build_input("my own draft")
    prompt_input._prompt_active = True

    assert prompt_input.has_input_text() is True

    empty_input: Any = _build_input("")
    empty_input._prompt_active = True

    assert empty_input.has_input_text() is False


def test_has_input_text_counts_stashed_text_between_prompts() -> None:
    # The prompt is rebuilding: the buffer is gone but the text is not.
    prompt_input: Any = _build_input("")
    prompt_input._resumed_buffer_text = "half-typed follow up"

    assert prompt_input.has_input_text() is True


def test_paused_buffer_text_is_restored_while_agent_runs() -> None:
    async def _run() -> None:
        prompt_input: Any = _build_input("half-typed follow up")
        prompt_input._agent_running = True
        prompt_input._prompt_active = True

        _resume = await prompt_input.pause_for_external_input()

        assert prompt_input._resumed_buffer_text == "half-typed follow up"
        # The user's own draft comes back even mid-turn, and it does not
        # consume the interrupt prefill slot.
        assert prompt_input._take_resumed_buffer_text() == "half-typed follow up"
        assert prompt_input._resumed_buffer_text is None

    asyncio.run(_run())


def test_placeholder_shows_prompt_suggestion_accept_hint() -> None:
    prompt_input = _build_input("")
    prompt_input._prompt_suggestion = "run tests"

    placeholder = prompt_input._build_placeholder()

    assert ("class:prompt-suggestion", "run tests") in placeholder
    assert any("[enter/tab to edit]" in text for _style, text, *_ in placeholder)


@pytest.mark.parametrize(
    "key", ["\r", "\t", "\x1b\r", "\x1b[13;3u"], ids=["enter", "tab", "alt-enter", "kitty-alt-enter"]
)
def test_prompt_suggestion_fills_restores_after_backspace_and_clears_on_submit(
    key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        async def eventually(predicate: Callable[[], bool]) -> None:
            async with asyncio.timeout(3):
                while not predicate():
                    if task.done():
                        task.result()
                        pytest.fail("Input finished before the expected state")
                    await asyncio.sleep(0.01)

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput()
            suggestion = "run tests"
            prompt.set_prompt_suggestion(suggestion)
            inputs = prompt._iter_inputs_inner()
            task = asyncio.create_task(anext(inputs))

            def suggestion_is_visible() -> bool:
                screen = prompt._session.app.renderer._last_screen
                if screen is None:
                    return False
                return any(
                    suggestion in "".join(cells[column].char for column in range(80))
                    for cells in screen.data_buffer.values()
                )

            try:
                await eventually(suggestion_is_visible)
                pipe.send_text(key)
                await eventually(lambda: prompt._session.default_buffer.text == suggestion)
                assert not task.done()
                assert prompt._session.default_buffer.cursor_position == len(suggestion)

                pipe.send_text("\x7f" * len(suggestion))
                await eventually(lambda: prompt._session.default_buffer.text == "" and suggestion_is_visible())
                assert not task.done()

                pipe.send_text(key)
                await eventually(lambda: prompt._session.default_buffer.text == suggestion)
                assert not task.done()

                pipe.send_text("\r")
                payload = await asyncio.wait_for(task, 3)
                assert payload.text == suggestion
                assert prompt._get_prompt_suggestion() is None
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


def test_running_placeholder_prompts_for_steering() -> None:
    prompt_input = _build_input("")
    prompt_input._agent_running = True
    prompt_input._prompt_suggestion = "run tests"

    placeholder = prompt_input._build_placeholder()

    assert placeholder == []


async def _wait_until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


@asynccontextmanager
async def _live_input(
    *, commands: bool = False, draft_store: SessionDraftStore | None = None, session_id: str | None = None
) -> AsyncGenerator[tuple[PipeInput, PromptToolkitInput, asyncio.Task[UserInputPayload]]]:
    with (
        pytest.MonkeyPatch.context() as patch_env,
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        patch_env.setenv("TERM", "xterm-256color")
        prompt = PromptToolkitInput(
            exit_as_input=True,
            command_info_provider=get_command_info_list if commands else None,
            draft_store=draft_store,
        )
        if session_id is not None:
            prompt.set_active_session(session_id)
        inputs = prompt._iter_inputs_inner()
        pending = asyncio.create_task(anext(inputs))
        try:
            await _wait_until(lambda: prompt._session.app.is_running)
            yield pipe, prompt, pending
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            await inputs.aclose()
            await prompt.stop()


@pytest.mark.parametrize(("exit_code", "original_text"), [(0, "draft"), (0, "draft\n"), (7, "draft")])
def test_ctrl_g_hands_off_terminal_and_restores_undoable_edit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, exit_code: int, original_text: str
) -> None:
    editor = tmp_path / "test editor.py"
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    editor.write_text(
        """
import sys
import time
from pathlib import Path

ready, release, code, draft = sys.argv[1:]
Path(ready).write_text(draft)
for _ in range(200):
    if Path(release).exists():
        break
    time.sleep(0.01)
else:
    sys.exit(91)
Path(draft).write_bytes(b"updated\\r\\nsecond line\\r\\n\\r\\n")
sys.exit(int(code))
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("VISUAL", shlex.join([sys.executable, str(editor), str(ready), str(release), str(exit_code)]))
    monkeypatch.setenv("EDITOR", "unused-editor")

    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            app = prompt._session.app
            buffer = prompt._session.default_buffer
            original = Document(original_text, cursor_position=2)
            buffer.set_document(original)
            pipe.send_text("\x07")
            await _wait_until(ready.exists)
            draft = Path(ready.read_text())
            try:
                assert not app.is_running
                assert draft.suffix == ".md"
                assert stat.S_IMODE(draft.stat().st_mode) == 0o600
                assert draft.read_text() == original_text
                assert not pending.done()
            finally:
                release.touch()
            await _wait_until(lambda: app.is_running)
            assert not draft.exists()
            assert not pending.done()
            if exit_code:
                assert prompt._toast == ("class:meta", f"Editor exited with code {exit_code}")
                assert buffer.document == original
            else:
                expected = "updated\nsecond line\n" + ("\n" if original_text.endswith("\n") else "")
                assert prompt._toast == ("class:meta", "Updated draft from editor")
                assert buffer.document == Document(expected)
                pipe.send_text("\x1f")
                await _wait_until(lambda: buffer.document == original)

    asyncio.run(run())


def test_ctrl_g_without_an_editor_keeps_draft_and_live_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.shutil.which", lambda _: None)

    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            original = Document("keep draft", cursor_position=3)
            prompt._session.default_buffer.set_document(original)
            pipe.send_text("\x07")
            await _wait_until(lambda: prompt._toast == ("class:meta", "No $EDITOR found"))
            assert prompt._session.app.is_running
            assert prompt._session.default_buffer.document == original
            assert not pending.done()

    asyncio.run(run())


def test_ctrl_r_searches_full_history_newest_first_and_supports_undo() -> None:
    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            buffer = prompt._session.default_buffer
            original = Document("current draft", cursor_position=3)
            buffer.set_document(original)
            full_entry = "First line " + "a" * 100 + "\nsecondary @hidden-marker"
            for entry in ("oldest", full_entry, "latest", full_entry, "  "):
                prompt._session.history.append_string(entry)

            pipe.send_text("\x12")
            await _wait_until(prompt._is_picker_open)
            pipe.send_text("\x1b[B\r")
            await _wait_until(lambda: buffer.text == "latest")
            pipe.send_text("\x1f")
            await _wait_until(lambda: buffer.document == original)

            pipe.send_text("\x12@hdn-mkr\r")
            await _wait_until(lambda: buffer.document == Document(full_entry))
            assert not prompt._is_picker_open()
            pipe.send_text("\x1f")
            await _wait_until(lambda: buffer.document == original)

            pipe.send_text("\x12nothing\x1b")
            await _wait_until(lambda: not prompt._is_picker_open())
            assert buffer.document == original
            assert prompt._session.app.is_running
            assert not pending.done()

    asyncio.run(run())


def test_ctrl_r_on_empty_history_shows_footer_feedback() -> None:
    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            pipe.send_text("\x12")
            await _wait_until(lambda: prompt._toast == ("class:meta", "No input history yet"))
            assert not prompt._is_picker_open()
            assert not pending.done()

    asyncio.run(run())


@pytest.mark.parametrize("dismissal", ["x", "\r", "\x07", "\x12", "\x1b"])
def test_question_mark_only_opens_help_on_empty_input(dismissal: str) -> None:
    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            overlay = prompt._shortcut_overlay
            assert overlay is not None
            pipe.send_text("?")
            await _wait_until(lambda: overlay.is_open)
            assert prompt._is_picker_open()
            assert prompt._session.default_buffer.text == ""
            pipe.send_text(dismissal)
            await _wait_until(lambda: not overlay.is_open)
            assert prompt._session.default_buffer.text == ""
            pipe.send_text("what?")
            await _wait_until(lambda: prompt._session.default_buffer.text == "what?")
            assert not prompt._is_picker_open()
            assert not pending.done()

    asyncio.run(run())


def test_idle_escape_rewinds_only_after_two_presses_and_running_escape_interrupts() -> None:
    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):

            async def arm_rewind() -> None:
                pipe.send_text("\x1b")
                await _wait_until(lambda: prompt._toast == ("class:meta", "esc again to rewind"))
                assert not pending.done()

            await arm_rewind()
            pipe.send_text("x\x7f")
            await _wait_until(lambda: prompt._toast is None and prompt._session.default_buffer.text == "")
            await arm_rewind()
            await _wait_until(lambda: prompt._toast is None)
            assert not pending.done()
            await arm_rewind()

            interrupted = asyncio.Event()
            prompt.set_agent_running(True)
            prompt.set_interrupt_handler(interrupted.set)
            assert prompt._toast is None
            pipe.send_text("\x1b")
            await asyncio.wait_for(interrupted.wait(), 0.5)
            assert not pending.done()

            prompt.set_interrupt_handler(None)
            prompt.set_agent_running(False)
            await arm_rewind()
            pipe.send_text("\x1b")
            assert (await asyncio.wait_for(pending, 3)).text == "/rewind"
            assert prompt._toast is None
            assert prompt._session.app.is_running

    asyncio.run(run())


def test_session_drafts_save_restore_clear_and_keep_session_undo_separate(tmp_path: Path) -> None:
    store = SessionDraftStore(tmp_path)
    store.save("one", "first saved draft")
    store.save("two", "second saved draft")

    async def run() -> None:
        async with _live_input(draft_store=store, session_id="one") as (pipe, prompt, pending):
            buffer = prompt._session.default_buffer
            assert buffer.text == "first saved draft"
            pipe.send_text(" updated")
            await _wait_until(lambda: store.load("one") == "first saved draft updated")

            prompt.set_active_session("two")
            assert buffer.text == "second saved draft"
            buffer.undo()
            assert buffer.text == "second saved draft"
            buffer.set_document(Document("saved on pause", 4))
            resume = await prompt.pause_for_external_input()
            assert store.load("two") == "saved on pause"
            resume()
            await _wait_until(lambda: prompt._session.app.is_running)
            assert buffer.document == Document("saved on pause", 4)
            pipe.send_text("\r")
            assert (await asyncio.wait_for(pending, 3)).text == "saved on pause"
            assert store.load("two") is None

            prompt.set_active_session("one")
            assert buffer.text == "first saved draft updated"
            prompt.set_active_session("new")
            assert buffer.text == ""
            buffer.set_document(Document("saved on exit"))

        assert store.load("new") == "saved on exit"
        assert store.load("one") == "first saved draft updated"
        assert store.load("two") is None

    asyncio.run(run())


def test_session_prefill_takes_priority_over_saved_draft(tmp_path: Path) -> None:
    store = SessionDraftStore(tmp_path)
    store.save("session", "saved")

    async def run() -> None:
        async with _live_input(draft_store=store) as (_, prompt, _):
            resume = await prompt.pause_for_external_input()
            prompt.set_next_prefill("pending prefill")
            prompt.set_active_session("session")
            resume()
            await _wait_until(lambda: prompt._session.app.is_running)
            assert prompt._session.default_buffer.text == "pending prefill"

    asyncio.run(run())


@pytest.mark.parametrize("command", ["/copy", "/rewind", "/fork-session", "/tasks"])
def test_inline_commands_keep_application_running_with_live_draft(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session.create(work_dir=tmp_path)
    answer = "assistant response " * 20
    session.conversation_history = [
        message.UserMessage(parts=message.text_parts_from_str("first question")),
        message.AssistantMessage(parts=message.text_parts_from_str(answer)),
        message.UserMessage(parts=message.text_parts_from_str("second question")),
        message.AssistantMessage(parts=message.text_parts_from_str("second answer")),
    ]
    agent = SimpleNamespace(session=session, profile=None)
    copy = Mock(return_value=True)
    monkeypatch.setattr("klaude_code.tui.command.copy_cmd.copy_to_clipboard", copy)
    monkeypatch.setattr("klaude_code.tui.command.fork_session_cmd.os.system", Mock(side_effect=AssertionError))

    async def run() -> None:
        async with _live_input(commands=True) as (pipe, prompt, pending):
            app = prompt._session.app
            reset = Mock(wraps=app.renderer.reset)
            monkeypatch.setattr(app.renderer, "reset", reset)
            pipe.send_text(command + "\r")
            payload = await asyncio.wait_for(pending, 3)
            assert payload.text == command
            assert app.is_running and not app.is_done
            original = Document("unsent draft", 4)
            prompt._session.default_buffer.set_document(original)
            async with asyncio.TaskGroup() as tasks:
                dispatch = tasks.create_task(
                    dispatch_command(payload, agent, submission_id="test", select_inline=prompt.choose_inline_option)
                )
                if command == "/tasks":
                    assert (await dispatch).open_task_panel
                    choices = [SelectItem(title=[("class:msg", "task\n")], value="task", search_text="task")]
                    task_choice = tasks.create_task(prompt.choose_task_action("Tasks", choices))
                    await _wait_until(prompt._is_picker_open)
                    pipe.send_text("\x1b")
                    assert await task_choice is None
                else:
                    await _wait_until(prompt._is_picker_open)
                    assert app.is_running
                    if command in {"/rewind", "/fork-session"}:
                        # Point at the boundary above the final user and inspect the row styles.
                        if command == "/fork-session":
                            pipe.send_text("\x1b[A")

                        def styled_boundary() -> bool:
                            picker = prompt._inline_picker
                            assert picker is not None and picker._list_window is not None
                            control = picker._list_window.content
                            assert isinstance(control, FormattedTextControl)
                            fragments = to_formatted_text(control.text)
                            return any("class:fork.selected-separator" in style for style, *_ in fragments) and any(
                                "class:fork.excluded" in style and "second question" in text
                                for style, text, *_ in fragments
                            )

                        await _wait_until(styled_boundary)
                    pipe.send_text("\r")
                    result = await dispatch
                    if command == "/copy":
                        copy.assert_called_once_with(answer.strip())
                        assert result.toast == f"Copied selected assistant message ({len(answer.strip())} chars)"
                        assert result.events is None
                    else:
                        assert result.operations is not None
                        expected = (
                            op.RewindWithSummaryOperation if command == "/rewind" else op.ForkAndSwitchSessionOperation
                        )
                        assert isinstance(result.operations[0], expected)
            assert not prompt._is_picker_open()
            assert prompt._session.default_buffer.document == original
            assert app.is_running and not app.is_done
            reset.assert_not_called()

    asyncio.run(run())


def test_inline_chooser_replaces_other_panel_and_resets_options_on_reopen() -> None:
    items = [SelectItem(title=[("class:msg", "choice\n")], value=1, search_text="choice")]

    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            pipe.send_text("?")
            await _wait_until(prompt._is_picker_open)
            async with asyncio.TaskGroup() as tasks:
                first = tasks.create_task(
                    prompt.choose_inline_option(
                        "Choose", items, pointer="*", use_search_filter=False, highlight_pointed_item=False
                    )
                )
                picker = prompt._inline_picker
                assert picker is not None and picker._list_window is not None
                await _wait_until(lambda: picker.is_open)
                assert prompt._shortcut_overlay is not None and not prompt._shortcut_overlay.is_open
                assert prompt._session.app.layout.current_window is picker._list_window
                control = picker._list_window.content
                assert isinstance(control, FormattedTextControl)
                assert ("class:pointer", " * ") in to_formatted_text(control.text)
                assert not any("class:highlighted" in style for style, *_ in to_formatted_text(control.text))
                pipe.send_text("ignored\r")
                assert await first == 1

                second = tasks.create_task(prompt.choose_inline_option("Choose again", items))
                await _wait_until(lambda: picker.is_open)
                assert ("class:pointer", " → ") in to_formatted_text(control.text)
                assert any("class:highlighted" in style for style, *_ in to_formatted_text(control.text))
                pipe.send_text("no match\r")
                await _wait_until(lambda: picker.input_text == "no match")
                assert not second.done()
                pipe.send_text("\x1b")
                await _wait_until(lambda: picker.input_text == "")
                pipe.send_text("\x1b")
                assert await second is None

            assert not prompt._is_picker_open()
            assert prompt._session.default_buffer.text == ""
            assert not pending.done()

    asyncio.run(run())


def test_inline_copy_picker_previews_scrolls_and_switches_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = Session.create(work_dir=tmp_path)
    long_code = "\n".join(f"echo step_{i:02d}" for i in range(1, 31))
    reply = "Intro explanation.\n\n```bash\n" + long_code + "\n```\n"
    session.conversation_history = [
        message.AssistantMessage(parts=message.text_parts_from_str(reply)),
    ]
    agent = SimpleNamespace(session=session, profile=None)
    copy = Mock(return_value=True)
    monkeypatch.setattr("klaude_code.tui.command.copy_cmd.copy_to_clipboard", copy)

    async def run() -> None:
        async with _live_input(commands=True) as (pipe, prompt, pending):
            pipe.send_text("/copy\r")
            payload = await asyncio.wait_for(pending, 3)
            async with asyncio.TaskGroup() as tasks:
                dispatch = tasks.create_task(
                    dispatch_command(payload, agent, submission_id="test", select_inline=prompt.choose_inline_option)
                )
                await _wait_until(prompt._is_picker_open)
                picker = prompt._inline_picker
                assert picker is not None and picker._preview_body_window is not None
                preview_control = picker._preview_body_window.content
                assert isinstance(preview_control, FormattedTextControl)

                def preview_plain() -> str:
                    return "".join(text for _style, text, *_ in to_formatted_text(preview_control.text))

                assert "echo step_01" in preview_plain()
                pipe.send_text("\x04")  # ctrl-d scrolls preview down
                await _wait_until(lambda: picker._preview_scroll > 0)
                assert "echo step_01" not in preview_plain()

                pipe.send_text("\x1b[B")  # down arrow moves to full reply and resets scroll
                await _wait_until(lambda: picker._pointed_at == 1 and picker._preview_scroll == 0)
                assert "Intro explanation." in preview_plain()

                pipe.send_text("\r")
                result = await dispatch
                copy.assert_called_once_with(reply.strip())
                assert result.toast == f"Copied selected assistant message ({len(reply.strip()):,} chars)"

            assert not prompt._is_picker_open()

    asyncio.run(run())


@pytest.mark.parametrize("clear_key", ["\x18", "\x03"])
def test_clear_then_undo_restores_the_live_draft(clear_key: str) -> None:
    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            buffer = prompt._session.default_buffer
            original = Document("草稿 draft\nnext", cursor_position=4)
            buffer.set_document(original)
            pipe.send_text(clear_key)
            await _wait_until(lambda: buffer.text == "")
            assert prompt._toast == ("class:meta", "Cleared input · ctrl-_ to undo")
            pipe.send_text("\x1f")
            await _wait_until(lambda: buffer.document == original)
            assert not pending.done()

    asyncio.run(run())


def test_idle_ctrl_c_arms_expires_and_cancels_on_other_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    clock = 100.0
    monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.time", SimpleNamespace(monotonic=lambda: clock))

    async def run() -> None:
        nonlocal clock
        async with _live_input() as (pipe, prompt, pending):
            pipe.send_text("\x03")
            await _wait_until(lambda: prompt._toast == ("class:meta", "ctrl-c again to exit"))
            assert prompt._idle_exit_deadline == 102.0
            assert not pending.done()

            clock = 102.0
            pipe.send_text("\x03")
            await _wait_until(lambda: prompt._idle_exit_deadline == 104.0)
            assert not pending.done()

            pipe.send_text("\x1b[D")
            await _wait_until(lambda: prompt._toast is None)
            assert prompt._idle_exit_deadline is None
            pipe.send_text("\x03")
            await _wait_until(lambda: prompt._idle_exit_deadline == 104.0)
            clock = 103.99
            pipe.send_text("\x03")
            assert (await asyncio.wait_for(pending, 3)).text == "exit"

    asyncio.run(run())


def test_running_ctrl_c_interrupts_and_keeps_the_live_draft() -> None:
    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            interrupt = Mock()
            prompt.set_agent_running(True)
            prompt.set_interrupt_handler(interrupt)
            buffer = prompt._session.default_buffer
            original = Document("draft", cursor_position=1)
            buffer.set_document(original)
            pipe.send_text("\x03")
            await _wait_until(lambda: interrupt.call_count == 1)
            assert buffer.document == original
            assert prompt._toast is None
            assert not pending.done()

    asyncio.run(run())


@pytest.mark.parametrize("directory", ["src", "docs with spaces"])
def test_directory_completion_drills_down_without_typing(
    directory: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / directory / "nested").mkdir(parents=True)
    (tmp_path / directory / "nested" / "file.txt").touch()
    monkeypatch.setattr("klaude_code.tui.input.completers.active_work_dir", lambda: tmp_path)

    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            buffer = prompt._session.default_buffer

            def selected(label: str) -> bool:
                state = buffer.complete_state
                return (
                    state is not None
                    and state.current_completion is not None
                    and state.current_completion.display_text == label
                )

            pipe.send_text("@")
            await _wait_until(lambda: selected(f"{directory}/"))
            pipe.send_text("\t")
            await _wait_until(lambda: selected(f"{directory}/nested/"))
            expected = f'@"{directory}/"' if " " in directory else f"@{directory}/"
            assert buffer.text == expected
            assert buffer.document.text_before_cursor.endswith("/")
            pipe.send_text("\r")
            await _wait_until(lambda: selected(f"{directory}/nested/file.txt"))
            pipe.send_text("file")
            await _wait_until(lambda: buffer.document.text_before_cursor.endswith("/file"))
            await _wait_until(lambda: selected(f"{directory}/nested/file.txt"))
            pipe.send_text("\t")
            filename = f"{directory}/nested/file.txt"
            expected = f'@"{filename}" ' if " " in directory else f"@{filename} "
            await _wait_until(lambda: buffer.text == expected)
            assert not pending.done()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("prefix", "key", "name", "submit"),
    [("/sta", "\r", "status", True), ("/sta", "\t", "status", False), ("/model", "\r", "model", False)],
)
def test_slash_completion_submits_only_zero_arg_commands_with_enter(
    prefix: str, key: str, name: str, submit: bool
) -> None:
    async def run() -> None:
        async with _live_input(commands=True) as (pipe, prompt, pending):
            buffer = prompt._session.default_buffer

            def has_selection() -> bool:
                state = buffer.complete_state
                return state is not None and state.current_completion is not None

            pipe.send_text(prefix)
            await _wait_until(has_selection)
            pipe.send_text(key)
            if submit:
                assert (await asyncio.wait_for(pending, 3)).text == f"/{name}"
            else:
                await _wait_until(lambda: buffer.text == f"/{name} ")
                assert not pending.done()

    asyncio.run(run())


def test_footer_toast_replaces_and_expires_without_adding_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.capture_clipboard_tag", lambda: None)

    async def run() -> None:
        async with _live_input() as (pipe, prompt, pending):
            prompt.set_status_lines((_metadata("in 10 · out 2"),))
            footer = prompt._get_input_footer_fragments()
            rows = prompt._get_reserved_non_input_rows()

            def footer_text() -> str:
                return "".join(fragment[1] for fragment in prompt._get_input_footer_fragments())

            pipe.send_text("\x16")
            await _wait_until(lambda: "No image in clipboard" in footer_text())
            previous_timer = prompt._toast_timer
            assert previous_timer is not None
            prompt.show_toast("Diffs folded", duration_s=0.05, style="class:warning")
            assert previous_timer.cancelled()
            assert "Diffs folded" in footer_text().splitlines()[0]
            assert prompt._get_input_footer_fragments()[-2:] == footer[-2:]
            assert prompt._get_reserved_non_input_rows() == rows
            await _wait_until(lambda: "Diffs folded" not in footer_text())
            assert prompt._get_input_footer_fragments() == footer
            assert prompt._get_reserved_non_input_rows() == rows
            assert not pending.done()
            prompt.show_toast("next")
            stop_timer = prompt._toast_timer
            assert stop_timer is not None
            await prompt.stop()
            assert stop_timer.cancelled()
            assert prompt._get_input_footer_fragments() == footer

    asyncio.run(run())


def test_show_toast_is_safe_without_running_loop() -> None:
    prompt = _build_input("")
    before = prompt._get_input_footer_height()
    prompt.show_toast("feedback")
    assert any("feedback" in fragment[1] for fragment in prompt._get_input_footer_fragments())
    assert prompt._get_input_footer_height() == before
    prompt.clear_toast()
    assert not any("feedback" in fragment[1] for fragment in prompt._get_input_footer_fragments())


@pytest.mark.parametrize("key", ["\x1b\r", "\x1b[13;3u", "\x1b[13;3:1u", "\r"])
def test_enter_delivery_preserves_input_processing_and_resets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    from klaude_code.tui.input import paste

    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(paste, "paste_state", paste.PasteBufferState())
    image = tmp_path / "test.png"
    image.write_bytes(b"image")
    marker = store_paste("x" * 2100, paste_dir=tmp_path)
    assert marker is not None
    text = f"review {marker} [image {image}]"
    expected = paste.expand_paste_markers_for_history(text)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            interrupt = Mock()
            prompt = PromptToolkitInput(request_interrupt=interrupt)
            prompt.set_agent_running(True)
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: prompt._session.app.is_running)
                prompt._mark_queued_edit_active(text)
                pipe.send_text(text + key)
                payload = await asyncio.wait_for(pending, 3)
                assert payload.text == expected
                assert payload.images and isinstance(payload.images[0], ImageFilePart)
                assert payload.images[0].file_path == str(image)
                assert payload.queued_edit
                assert payload.delivery == ("steering" if key == "\r" else "follow_up")
                interrupt.assert_not_called()

                pipe.send_text("next\r")
                payload = await asyncio.wait_for(anext(inputs), 3)
                assert payload.text == "next" and payload.delivery == "steering"
                assert not payload.queued_edit
                pipe.send_text("\x1b")
                await _wait_until(lambda: interrupt.call_count == 1)
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


@pytest.mark.parametrize("retrieve_key", ["\x1b[A", "\x1b\x1b[A"])
@pytest.mark.parametrize(
    ("steering", "submit_key", "delivery"),
    [((), "\r", "steering"), (("steer one", "steer two"), "\x1b\r", "follow_up")],
)
def test_queue_retrieval_edits_all_messages_and_resubmits_with_selected_delivery(
    monkeypatch: pytest.MonkeyPatch,
    retrieve_key: str,
    steering: tuple[str, ...],
    submit_key: str,
    delivery: str,
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            interrupt = Mock()
            prompt = PromptToolkitInput(request_interrupt=interrupt)
            prompt.set_agent_running(True)
            follow_ups = ("follow one", "follow two")
            prompt.set_pending_messages(steering)
            prompt.set_pending_follow_ups(follow_ups)
            calls = 0

            async def dequeue() -> tuple[str, ...]:
                nonlocal calls
                calls += 1
                prompt.set_pending_messages(())
                prompt.set_pending_follow_ups(())
                return (*steering, *follow_ups)

            prompt.set_dequeue_pending_messages(dequeue)
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: prompt._session.app.is_running)
                pipe.send_text("\x1b")
                await _wait_until(lambda: interrupt.call_count == 1)
                assert calls == 0
                assert prompt._session.default_buffer.text == ""
                assert prompt._bottom_bar.has_pending_messages

                pipe.send_text(retrieve_key)
                expected = "\n\n".join((*steering, *follow_ups))
                await _wait_until(lambda: prompt._session.default_buffer.text == expected)
                assert calls == 1
                assert not prompt._bottom_bar.has_pending_messages
                pipe.send_text(" edited" + submit_key)
                payload = await asyncio.wait_for(pending, 3)
                assert payload.text == expected + " edited"
                assert payload.delivery == delivery
                assert payload.queued_edit
                assert split_queued_message_edit_text(payload.text) == (payload.text,)
                assert calls == 1
                interrupt.assert_called_once()
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


def test_alt_up_prepends_queued_messages_to_existing_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput()
            prompt.set_pending_messages(("steer",))
            prompt.set_pending_follow_ups(("follow",))

            async def dequeue() -> tuple[str, ...]:
                prompt.set_pending_messages(())
                prompt.set_pending_follow_ups(())
                return ("steer", "follow")

            prompt.set_dequeue_pending_messages(dequeue)
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: prompt._session.app.is_running)
                hint = "↑ to edit"
                assert prompt._bottom_bar._pending_header(0).endswith(f" · {hint}")
                pipe.send_text("draft")
                await _wait_until(lambda: prompt._session.default_buffer.text == "draft")
                assert prompt._bottom_bar._pending_header(0).endswith(f" · alt-{hint}")
                pipe.send_text("\x1b\x1b[A")
                expected = "steer\n\nfollow\n\ndraft"
                await _wait_until(lambda: prompt._session.default_buffer.text == expected)
                pipe.send_text("\r")
                payload = await asyncio.wait_for(pending, 3)
                assert payload.text == expected
                assert payload.queued_edit and payload.delivery == "steering"
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


@pytest.mark.parametrize("key", ["\n", "\x1b[13;2u", "\x1b[13;2~"])
def test_newline_keys_still_insert_newline(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput()
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: prompt._session.app.is_running)
                pipe.send_text("first" + key + "second\r")
                payload = await asyncio.wait_for(pending, 3)
                assert payload.text == "first\nsecond" and payload.delivery == "steering"
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


def test_submissions_keep_application_running_and_reset_only_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            started, ended = Mock(), Mock()
            prompt = PromptToolkitInput(on_prompt_start=started, on_prompt_end=ended)
            app = prompt._session.app
            reset = Mock(wraps=app.renderer.reset)
            monkeypatch.setattr(app.renderer, "reset", reset)
            inputs = cast(AsyncGenerator[UserInputPayload], prompt.iter_inputs())
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: app.is_running)
                reset_count = reset.call_count
                prompt._mark_queued_edit_active("first")
                prompt.set_prompt_suggestion("suggestion")
                pipe.send_text("first\r")
                first = await asyncio.wait_for(pending, 3)
                assert first.text == "first" and first.queued_edit
                assert app.is_running and not app.is_done
                assert prompt._session.default_buffer.text == ""
                assert prompt._get_prompt_suggestion() is None
                ended.assert_not_called()

                # The runner can await work while the same application accepts more input.
                pipe.send_text("second\r")
                await _wait_until(lambda: "second" in prompt._session.history.get_strings())
                second = await asyncio.wait_for(anext(inputs), 3)
                assert second.text == "second" and not second.queued_edit
                assert prompt._session.default_buffer.text == ""
                assert reset.call_count == reset_count
                started.assert_called_once()
                ended.assert_not_called()

                await _wait_until(lambda: "second" in prompt._session.default_buffer._working_lines)
                pipe.send_text("\x1b[A")
                await _wait_until(lambda: prompt._session.default_buffer.text == "second")
                pipe.send_text("\r")
                assert (await asyncio.wait_for(anext(inputs), 3)).text == "second"
                prompt.set_next_prefill("retry me")
                assert prompt._session.default_buffer.document == Document("retry me", 8)
                assert prompt._next_prefill_text is None
                assert reset.call_count == reset_count
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()
            assert not app.is_running
            ended.assert_called_once()

    asyncio.run(run())


@pytest.mark.parametrize("exit_while_paused", [False, True])
def test_pause_after_submission_restores_draft_once_and_host_exit_finishes(
    monkeypatch: pytest.MonkeyPatch, exit_while_paused: bool
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput()
            app = prompt._session.app
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: app.is_running)
                pipe.send_text("first\r")
                assert (await asyncio.wait_for(pending, 3)).text == "first"
                prompt.set_agent_running(True)
                prompt._session.default_buffer.document = Document("draft", 2)
                prompt._mark_queued_edit_active("draft")
                prompt.set_prompt_suggestion("suggestion")
                # Pause must complete even while the input generator is suspended at yield.
                resume = await asyncio.wait_for(prompt.pause_for_external_input(), 3)
                resume_nested = await prompt.pause_for_external_input()
                assert not app.is_running
                resume_nested()
                await asyncio.sleep(0)
                assert not app.is_running
                if exit_while_paused:
                    prompt.request_exit()
                    with pytest.raises(StopAsyncIteration):
                        await asyncio.wait_for(anext(inputs), 3)
                    resume()
                else:
                    resume()
                    await _wait_until(lambda: app.is_running)
                    assert prompt._session.default_buffer.document == Document("draft", 2)
                    assert prompt._resumed_buffer_text is None
                    assert prompt._resumed_cursor_position is None
                    assert prompt._get_prompt_suggestion() == "suggestion"
                    pipe.send_text("\r")
                    payload = await asyncio.wait_for(anext(inputs), 3)
                    assert payload.text == "draft" and payload.queued_edit
                    assert prompt._get_prompt_suggestion() is None
                    assert prompt._session.default_buffer.text == ""
                    prompt.request_exit()
                    with pytest.raises(StopAsyncIteration):
                        await asyncio.wait_for(anext(inputs), 3)
                assert not app.is_running
                assert not prompt.ended_by_tty_eof
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


@pytest.mark.parametrize(
    "key",
    [
        "exit\r",
        "quit\r",
        ":q\r",
        "/exit\r",
        "\x03\x03",
        "\x04",
        "/model\r",
        "/login\r",
        "/logout\r",
        "/manage-providers\r",
    ],
)
@pytest.mark.parametrize("exit_as_input", [False, True])
def test_exit_releases_stdin_and_can_restart_after_cancelled_confirmation(
    monkeypatch: pytest.MonkeyPatch, key: str, exit_as_input: bool
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput(exit_as_input=exit_as_input)
            app = prompt._session.app
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: app.is_running)
                pipe.send_text("first\r")
                await asyncio.wait_for(pending, 3)
                pipe.send_text(key)
                await _wait_until(lambda: not app.is_running)
                if not exit_as_input and key in {"\x03\x03", "\x04"}:
                    with pytest.raises(KeyboardInterrupt if key.startswith("\x03") else EOFError):
                        await anext(inputs)
                else:
                    payload = await asyncio.wait_for(anext(inputs), 3)
                    assert payload.text == (key.rstrip("\r") if key.endswith("\r") else "exit")
                    assert not app.is_running
                    pending = asyncio.create_task(anext(inputs))
                    await _wait_until(lambda: app.is_running)
                    pipe.send_text("continue\r")
                    assert (await asyncio.wait_for(pending, 3)).text == "continue"
                assert not prompt.ended_by_tty_eof
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


@pytest.mark.parametrize("exit_as_input", [False, True])
def test_closed_input_marks_tty_eof_and_ends_prompt(monkeypatch: pytest.MonkeyPatch, exit_as_input: bool) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    monkeypatch.setenv("TERM", "xterm-256color")

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput(exit_as_input=exit_as_input)
            assert not prompt.ended_by_tty_eof
            inputs = prompt._iter_inputs_inner()
            pending = asyncio.create_task(anext(inputs))
            try:
                await _wait_until(lambda: prompt._session.app.is_running)
                pipe.close()
                with pytest.raises(StopAsyncIteration if exit_as_input else EOFError):
                    await asyncio.wait_for(pending, 3)
                assert prompt.ended_by_tty_eof
                assert not prompt._session.app.is_running
            finally:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                await inputs.aclose()
                await prompt.stop()

    asyncio.run(run())


def test_running_prompt_uses_cyan_style() -> None:
    prompt_input = _build_input("")

    assert prompt_input._get_prompt_message() == [("class:prompt", USER_MESSAGE_MARK)]

    prompt_input._agent_running = True

    assert prompt_input._get_prompt_message() == [("class:prompt.running", USER_MESSAGE_MARK)]


def test_running_btw_input_uses_magenta_prompt_and_rules() -> None:
    prompt_input = _build_input("/btw explain this")
    prompt_input._agent_running = True

    assert prompt_input._get_prompt_message() == [("class:prompt", USER_MESSAGE_MARK)]
    assert prompt_input._get_input_top_rule_fragments() == [("class:input.rule.btw", "─" * 80)]
    assert prompt_input._get_input_bottom_rule_fragments() == [("class:input.rule.btw", "─" * 80)]


def test_btw_prefix_shows_inline_placeholder() -> None:
    processor = _BtwPlaceholderProcessor()
    transformation_input = TransformationInput(
        buffer_control=BufferControl(),
        lineno=0,
        document=Document("/btw ", cursor_position=5),
        source_to_display=lambda position: position,
        fragments=[("", "/btw ")],
        width=80,
        height=1,
    )
    transformation = processor.apply_transformation(transformation_input)

    assert transformation.fragments == [("", "/btw "), ("class:placeholder", "Ask a side question")]


def _assert_status_spinner(fragments: StyleAndTextTuples, frame: int = 0, *, inline: bool = False) -> None:
    indent = "  " if inline else ""
    assert fragments[0] == ("class:meta", f"{indent}{STATUS_SPINNER_FRAMES[frame]} ")


def test_status_lines_render_above_prompt() -> None:
    prompt_input = _build_input("")

    prompt_input.set_status_lines(
        (_status("Loading..."), _metadata("in 10")), separator_text="1m51s · esc to interrupt"
    )
    bar = prompt_input._bottom_bar

    assert bar._visible_status_lines() == (_status("Loading..."),)
    assert bar._running_separator_label == "1m51s · esc to interrupt"
    fragments = bar._get_status_fragments()
    _assert_status_spinner(fragments)
    assert fragments[1:] == [("class:meta", "Loading...")]
    assert bar.metadata_footer_lines == ("in 10",)


def test_startup_loading_survives_agent_status_clear_without_marking_agent_running() -> None:
    async def _scenario() -> None:
        prompt_input = _build_input("")
        bar = prompt_input._bottom_bar

        prompt_input.set_startup_loading(True)

        assert prompt_input._is_agent_running() is False
        assert prompt_input._build_placeholder() == []
        fragments = bar._get_status_fragments()
        _assert_status_spinner(fragments)
        assert fragments[1:] == [("class:meta", "Loading session…")]
        assert bar._status_spinner_interval == 0.07

        prompt_input.set_status_lines((_status("Replaying…"),))
        prompt_input.set_status_lines(())

        assert bar._get_status_fragments() == fragments

        prompt_input.set_startup_loading(False)

        assert bar._get_status_fragments() == []
        bar.stop()

    asyncio.run(_scenario())


def test_agent_running_animates_waiting_without_status_lines() -> None:
    async def _scenario() -> None:
        invalidations = SimpleNamespace(count=0)
        prompt_input = _build_input("", invalidations=invalidations)
        bar = prompt_input._bottom_bar

        with (
            patch("klaude_code.tui.input.prompt_status_bar._STATUS_SPINNER_INTERVAL_SECONDS", 0.01),
            patch("klaude_code.tui.input.prompt_status_bar.stdout_writable", return_value=True),
        ):
            prompt_input.set_agent_running(True)
            spinner_task = bar._status_spinner_task
            initial_frame = bar._status_spinner_frame

            assert spinner_task is not None
            fragments = bar._get_status_fragments()
            _assert_status_spinner(fragments, initial_frame)
            assert fragments[1:] == [("class:meta", "Loading…")]

            await asyncio.sleep(0.03)

            assert bar._status_spinner_frame != initial_frame
            assert invalidations.count > 1
            animated = bar._get_status_fragments()
            _assert_status_spinner(animated, bar._status_spinner_frame)
            assert animated[0] != fragments[0]
            assert animated[1:] == fragments[1:]

            prompt_input.set_agent_running(False)
            assert bar._status_spinner_task is None
            assert spinner_task.cancelled() or spinner_task.cancelling()

        bar.stop()

    asyncio.run(_scenario())


def test_status_window_height_stays_stable_until_status_clears() -> None:
    prompt_input = _build_input("")

    assert prompt_input._bottom_bar._status_window_height() == 1

    prompt_input.set_status_lines(
        (_status("Loading..."), _metadata("in 10")), separator_text="1m51s · esc to interrupt"
    )
    prompt_input.set_status_lines((_status("Loading..."),))

    assert prompt_input._bottom_bar._status_window_height() == 1

    prompt_input.set_status_lines(())

    assert prompt_input._bottom_bar._status_window_height() == 1


def test_status_window_height_resets_after_sub_agent_rows_disappear() -> None:
    prompt_input = _build_input("")
    bar = prompt_input._bottom_bar

    prompt_input.set_status_lines(
        (
            _status("Loading…"),
            _status("Finder: searching"),
            _status("Reviewer: checking"),
            _status("Executor: testing"),
        )
    )
    assert bar._status_window_height() == 4

    prompt_input.set_status_lines((_status("Loading…"),))

    assert bar._status_window_height() == 1
    assert bar._status_window_height() == 1


def test_status_reserved_height_shrinks_with_remaining_status_rows() -> None:
    prompt_input = _build_input("")
    bar = prompt_input._bottom_bar

    prompt_input.set_status_lines(
        (
            _status("Loading…"),
            _status("Finder: searching"),
            _status("Reviewer: checking"),
        )
    )
    prompt_input.set_status_lines((_status("Loading…"),))

    assert bar._status_window_height() == 1
    fragments = bar._get_status_fragments()
    _assert_status_spinner(fragments)
    assert fragments[1:] == [("class:meta", "Loading…")]


def test_running_fallback_uses_only_its_visible_row() -> None:
    async def _scenario() -> None:
        prompt_input = _build_input("")
        bar = prompt_input._bottom_bar

        prompt_input.set_status_lines(
            (
                _status("Loading…"),
                _status("Finder: searching"),
                _status("Reviewer: checking"),
            )
        )
        prompt_input.set_agent_running(True)
        prompt_input.set_status_lines((_metadata("in 1k"),))

        assert bar._status_window_height() == 1
        assert bar._status_window_height() == 1

        prompt_input.set_agent_running(False)
        assert bar._status_window_height() == 1
        bar.stop()

    asyncio.run(_scenario())


def test_status_top_spacer_is_always_reserved() -> None:
    prompt_input = _build_input("")
    bar = prompt_input._bottom_bar

    prompt_input.set_status_lines((_status("Loading…"),))
    assert bar.reserved_layout_rows() == 2

    prompt_input.set_status_lines((_status("Bashing…"),))
    assert bar.reserved_layout_rows() == 2

    prompt_input.set_status_lines((_metadata("in 1k"),))
    assert bar.reserved_layout_rows() == 2


def test_stream_end_collapses_height_immediately() -> None:
    """An ended stream needs no future scrollback write to release its rows."""

    async def _scenario() -> None:
        prompt_input = _build_input("")
        bar = prompt_input._bottom_bar

        prompt_input.set_status_lines((_status("Thinking…"),))
        assert bar.reserved_layout_rows() == 2

        prompt_input.set_stream_lines(("reasoning preview tail",))
        assert bar.reserved_layout_rows() == 3

        prompt_input.set_stream_lines((), end_of_stream=True)
        assert len(bar._stream_lines) == 0
        assert bar._stream_lines == ()
        assert bar.reserved_layout_rows() == 2

    asyncio.run(_scenario())


def test_status_clear_releases_height_without_a_timer() -> None:
    async def _scenario() -> None:
        invalidations = SimpleNamespace(count=0)
        prompt_input = _build_input("", invalidations=invalidations)
        bar = prompt_input._bottom_bar

        prompt_input.set_status_lines((_status("Typing…"),), separator_text="13s · esc to interrupt")
        assert bar._status_window_height() == 1

        prompt_input.set_status_lines((), separator_text=None)
        assert bar._status_lines == ()
        assert bar._get_status_fragments() == []
        assert bar._status_window_height() == 1

        prompt_input.set_status_lines((_status("Loading…"),), separator_text="14s · esc to interrupt")
        assert bar._status_window_height() == 1

    asyncio.run(_scenario())


def test_metadata_footer_survives_status_only_and_clear_updates() -> None:
    prompt_input = _build_input("")
    bar = prompt_input._bottom_bar

    prompt_input.set_status_lines((_status("Typing…"), _metadata("in 10 · out 2")))
    prompt_input.set_status_lines((_status("Typing…"),))

    assert bar.metadata_footer_lines == ("in 10 · out 2",)

    prompt_input.set_status_lines(())

    assert bar.metadata_footer_lines == ("in 10 · out 2",)


def test_running_separator_follows_status_sink_snapshot() -> None:
    prompt_input = _build_input("")

    prompt_input.set_status_lines((_status("Loading..."),), separator_text="1m51s · esc to interrupt")
    prompt_input.set_status_lines((), separator_text="1m52s · esc to interrupt")

    assert prompt_input._bottom_bar._running_separator_label == "1m52s · esc to interrupt"


def test_bottom_line_updates_skip_unchanged_invalidations() -> None:
    invalidations = SimpleNamespace(count=0)
    prompt_input = _build_input("", invalidations=invalidations)

    prompt_input.set_stream_lines(("tail",))
    prompt_input.set_stream_lines(("tail",))
    prompt_input.set_status_lines((_status("Loading..."),))
    prompt_input.set_status_lines((_status("Loading..."),))
    prompt_input.set_pending_messages(("queued",))
    prompt_input.set_pending_messages(("queued",))

    assert invalidations.count == 3


def test_input_footer_renders_interrupt_hint_after_context() -> None:
    prompt_input: Any = _build_input("")
    prompt_input._agent_running = True
    prompt_input._bottom_bar._running_separator_label = "1m51s · esc to interrupt"

    assert prompt_input._get_input_footer_height() == 2
    assert prompt_input._get_input_footer_fragments()[-9:] == [
        ("class:meta", " · "),
        ("class:meta", "1m51s · esc to interrupt"),
        ("", "\n"),
        ("", "  "),
        ("class:accent.cyan", "alt-enter"),
        ("class:prompt-context", " task end"),
        ("class:meta", " · "),
        ("class:accent.cyan", "tab"),
        ("class:prompt-context", " side question"),
    ]

    prompt_input._agent_running = True
    prompt_input._session.default_buffer.text = "/btw ask this"

    assert prompt_input._get_input_footer_fragments()[-5:] == [
        ("class:accent.cyan", "enter"),
        ("class:prompt-context", " ask"),
        ("class:meta", " · "),
        ("class:accent.cyan", "tab"),
        ("class:prompt-context", " task input"),
    ]


@pytest.mark.parametrize("columns", [24, 200])
@pytest.mark.parametrize("running", [False, True])
def test_transcript_mode_and_toast_reuse_footer_row(columns: int, running: bool) -> None:
    prompt = _build_input("")
    detail = TranscriptDetail()
    prompt._transcript_detail = detail
    prompt._agent_running = running
    prompt.set_status_lines((_metadata("in 10 · out 2"),))
    output = SimpleNamespace(get_size=lambda: Size(rows=30, columns=columns))

    def footer() -> list[str]:
        return "".join(text for _, text, *_ in prompt._get_input_footer_fragments()).splitlines()

    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=output)):
        original = footer()
        height = prompt._get_reserved_non_input_rows()
        assert " · expanded" not in original[0] and " · diffs" not in original[0]
        detail.toggle()
        expected = "expanded" if columns == 24 else "expanded · ctrl-o"
        assert footer()[0].endswith(expected)
        assert footer()[1:] == original[1:]
        assert prompt._get_reserved_non_input_rows() == height
        prompt.show_toast("Expanded view")
        assert footer()[0].endswith("Expanded view")
        assert footer()[1:] == original[1:]
        assert prompt._get_reserved_non_input_rows() == height
        prompt.clear_toast()
        assert footer()[0].endswith(expected)
        detail.toggle()
        detail.toggle_diffs()
        expected = "diffs" if columns == 24 else "diffs expanded · ctrl-t"
        assert footer()[0].endswith(expected)
        assert get_cwidth(footer()[0]) <= columns
        assert footer()[1:] == original[1:]
        assert prompt._get_reserved_non_input_rows() == height
        detail.toggle_diffs()
        assert footer() == original


@pytest.mark.parametrize(
    ("columns", "rows", "expected_hints"),
    [
        (40, 24, ["alt-enter task end · tab side question"]),
        (39, 24, ["alt-enter task end", "tab side question"]),
        (34, 7, []),
    ],
)
def test_running_footer_fits_terminal(columns: int, rows: int, expected_hints: list[str]) -> None:
    prompt_input = _build_input("draft")
    prompt_input._agent_running = True
    prompt_input.set_status_lines((_metadata("in 10 · out 2"),))
    output = SimpleNamespace(get_size=lambda: Size(rows=rows, columns=columns))
    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=output)):
        lines = "".join(text for _style, text, *_ in prompt_input._get_input_footer_fragments()).splitlines()
        assert prompt_input._get_input_footer_height() == len(lines)

    assert lines[1:] == [*(f"  {hint}" for hint in expected_hints), "  in 10 · out 2"]


def test_running_side_question_footer_keeps_completion_ahead_of_submit() -> None:
    prompt_input: Any = _build_input("/btw @AGE")
    prompt_input._agent_running = True
    buffer = prompt_input._session.default_buffer
    buffer.complete_state = CompletionState(buffer.document, completions=[Completion("@AGENTS.md")])
    fragments = prompt_input._get_input_footer_fragments()

    assert fragments[-1] == ("class:meta", " · enter to accept")
    assert prompt_input._get_input_footer_height() == 2


def test_input_footer_context_name_uses_context_color() -> None:
    prompt_input: Any = _build_input("")

    fragments = prompt_input._build_prompt_context_fragments(prefix="  ")

    assert fragments[0] == ("class:placeholder", "  ")
    assert fragments[1][0] == "class:prompt-context"


def test_input_footer_model_separator_uses_upright_metadata_style() -> None:
    prompt_input = _build_input("")
    with (
        patch("klaude_code.tui.input.prompt_toolkit._get_git_info_cached", return_value=("repo", "main")),
        patch("klaude_code.tui.input.prompt_toolkit.active_work_dir", return_value=Path("repo")),
    ):
        fragments = prompt_input._build_prompt_context_fragments()

    assert fragments[1:5] == [
        ("class:prompt-context", "repo"),
        ("class:prompt-context italic", " (main)"),
        ("class:meta", " > "),
        ("class:accent.blue", "test-model"),
    ]


def test_input_footer_context_renders_model_provider() -> None:
    prompt_input: Any = _build_input("")

    assert prompt_input._build_prompt_context_fragments()[-2:] == [
        ("class:accent.blue", "test-model"),
        ("class:prompt-context", " via test-provider"),
    ]


def test_input_footer_context_renders_model_effort() -> None:
    prompt_input: Any = _build_input("")
    prompt_input._get_session_info = lambda: SessionInfoSnapshot(
        model_config_name="test-model",
        provider_name="test-provider",
        effort="high",
    )

    assert prompt_input._build_prompt_context_fragments()[-3:] == [
        ("class:accent.blue", "test-model"),
        ("class:accent.blue", " high"),
        ("class:prompt-context", " via test-provider"),
    ]


def test_input_footer_context_does_not_repeat_effort_from_model_suffix() -> None:
    prompt_input: Any = _build_input("")
    prompt_input._get_session_info = lambda: SessionInfoSnapshot(
        model_config_name="test-model:xhigh@test-provider",
        provider_name="test-provider",
        effort="xhigh",
    )

    rendered = "".join(text for _style, text, *_ in prompt_input._build_prompt_context_fragments())

    assert "test-model:xhigh via test-provider" in rendered
    assert "xhigh xhigh" not in rendered


def test_input_footer_context_prefers_the_active_model() -> None:
    """The stored selector can be one that fell back; the bar names what runs."""
    prompt_input: Any = _build_input("")
    prompt_input._get_session_info = lambda: SessionInfoSnapshot(
        active_model_name="sonnet",
        model_config_name="opus@anthropic",
        provider_name="test-provider",
    )

    rendered = "".join(text for _style, text, *_ in prompt_input._build_prompt_context_fragments())

    assert "sonnet via test-provider" in rendered
    assert "opus" not in rendered


def test_input_footer_context_falls_back_to_the_configured_model() -> None:
    """No active model reported (initialization, or no agent yet): use the selector."""
    prompt_input: Any = _build_input("")
    prompt_input._get_session_info = lambda: SessionInfoSnapshot(
        active_model_name=None,
        model_config_name="opus@anthropic",
        provider_name="test-provider",
    )

    rendered = "".join(text for _style, text, *_ in prompt_input._build_prompt_context_fragments())

    assert "opus via test-provider" in rendered


def _build_model_picker_input(get_catalog: Callable[[], Awaitable[ModelCatalog | None]]) -> Any:
    prompt_input = cast(Any, _build_input("draft"))
    prompt_input._prompt_active = True
    prompt_input._get_model_catalog = get_catalog
    prompt_input._session = SimpleNamespace(
        default_buffer=prompt_input._session.default_buffer,
        app=SimpleNamespace(
            is_running=True,
            is_done=False,
            create_background_task=asyncio.create_task,
            exit=Mock(),
            _running_in_terminal_f=None,
        ),
    )
    picker = Mock(is_open=False)
    picker.open.side_effect = lambda: setattr(picker, "is_open", True)
    prompt_input._model_picker = picker
    return prompt_input


@pytest.mark.parametrize(
    ("selector", "active_selector", "live_effort", "expected_base", "expected_effort"),
    [
        ("test-model:xhigh@test-provider", None, None, "test-model@test-provider", "xhigh"),
        ("test-model", None, None, "test-model@test-provider", None),
        ("test-model@test-provider", "another-model@test-provider", "low", "another-model@test-provider", "low"),
        (None, "another-model@test-provider", "low", "another-model@test-provider", "low"),
    ],
)
def test_model_picker_prefill_targets_the_current_row(
    selector: str | None,
    active_selector: str | None,
    live_effort: str | None,
    expected_base: str | None,
    expected_effort: str | None,
) -> None:
    async def _run() -> None:
        async def get_catalog() -> ModelCatalog:
            return ModelCatalog(
                models=[
                    ModelCatalogEntry(
                        selector="test-model@test-provider",
                        model_name="test-model",
                        provider="test-provider",
                        supported_efforts=["low", "medium", "high", "xhigh"],
                        default_effort="medium",
                    ),
                    ModelCatalogEntry(
                        selector="another-model@test-provider", model_name="another-model", provider="test-provider"
                    ),
                ],
                revision=1,
                model_efforts={"another-model@test-provider": "high"},
            )

        prompt_input = _build_model_picker_input(get_catalog)
        active_name, _, active_provider = (active_selector or "").partition("@")
        prompt_input._get_session_info = lambda: SessionInfoSnapshot(
            model_config_name=selector,
            active_model_name=active_name or None,
            provider_name=active_provider or None,
            effort=live_effort,
        )

        prompt_input._open_model_picker()
        await prompt_input._model_catalog_task

        content = prompt_input._model_picker.set_content.call_args.kwargs
        assert content["models"]
        assert content["initial_selector"] == expected_base
        assert content["initial_effort"] == expected_effort
        assert content["model_efforts"] == {"another-model@test-provider": "high"}
        prompt_input._model_picker.open.assert_called_once()

    asyncio.run(_run())


@pytest.mark.parametrize("speed", [None, "ultra"])
@pytest.mark.parametrize("selector", [None, "primary:fast@test-provider"])
def test_model_picker_prefills_speed_from_active_fallback(speed: str | None, selector: str | None) -> None:
    async def _run() -> None:
        async def get_catalog() -> ModelCatalog:
            return ModelCatalog(
                models=[
                    ModelCatalogEntry(
                        selector=f"{model}@test-provider",
                        model_name=model,
                        provider="test-provider",
                        supported_speeds=["fast", "ultra"],
                    )
                    for model in ("primary", "backup")
                ],
                revision=1,
            )

        prompt_input = _build_model_picker_input(get_catalog)
        prompt_input._get_session_info = lambda: SessionInfoSnapshot(
            model_config_name=selector,
            active_model_name="backup",
            provider_name="test-provider",
            speed=speed,
        )
        prompt_input._open_model_picker()
        await prompt_input._model_catalog_task

        content = prompt_input._model_picker.set_content.call_args.kwargs
        assert content["initial_selector"] == "backup@test-provider"
        assert content["initial_speed"] == speed

    asyncio.run(_run())


def test_model_picker_fetches_fresh_catalog_groups(monkeypatch: pytest.MonkeyPatch) -> None:
    import klaude_code.tui.input.prompt_toolkit as module

    monkeypatch.setattr(module, "load_config", Mock(side_effect=AssertionError("Local config is unavailable")))

    async def _run() -> None:
        requests = 0

        async def get_catalog() -> ModelCatalog:
            nonlocal requests
            requests += 1
            return ModelCatalog(
                models=[
                    ModelCatalogEntry(
                        selector=f"model-{requests}@remote", model_name=f"model-{requests}", provider="remote"
                    ),
                    ModelCatalogEntry(selector="other@catalog", model_name="other", provider="catalog"),
                ],
                revision=requests,
            )

        prompt_input = _build_model_picker_input(get_catalog)
        picker = prompt_input._model_picker
        for index in (1, 2):
            prompt_input._open_model_picker()
            await prompt_input._model_catalog_task
            models = picker.set_content.call_args.kwargs["models"]
            assert [m.selector for m in models] == [f"model-{index}@remote", "other@catalog"]
            prompt_input._open_model_picker()
            assert requests == index
            picker.is_open = False
        assert requests == 2

    asyncio.run(_run())


@pytest.mark.parametrize("interruption", [None, "pause", "task", "exit", "stop", "done"])
def test_pending_model_catalog_deduplicates_and_does_not_steal_focus(interruption: str | None) -> None:
    async def _run() -> None:
        started = asyncio.Event()
        release = asyncio.Event()
        requests = 0

        async def get_catalog() -> ModelCatalog:
            nonlocal requests
            requests += 1
            started.set()
            await release.wait()
            return ModelCatalog(
                models=[ModelCatalogEntry(selector="remote@catalog", model_name="remote", provider="catalog")],
                revision=1,
            )

        prompt_input = _build_model_picker_input(get_catalog)
        picker = prompt_input._model_picker
        prompt_input._open_model_picker()
        task = prompt_input._model_catalog_task
        prompt_input._open_model_picker()
        await started.wait()
        prompt_input._open_model_picker()
        assert requests == 1
        picker.open.assert_not_called()
        assert prompt_input._session.default_buffer.text == "draft"

        if interruption == "pause":
            pause = asyncio.create_task(prompt_input.pause_for_external_input())
            await asyncio.sleep(0)
            prompt_input._prompt_active = False
            prompt_input._prompt_pause_waiter.set_result(None)
            resume = await pause
            resume()
            prompt_input._prompt_active = True
        elif interruption == "task":
            prompt_input._task_picker = Mock(is_open=True)
        elif interruption == "exit":
            prompt_input.request_exit()
        elif interruption == "stop":
            await prompt_input.stop()
        elif interruption == "done":
            prompt_input._session.app.is_done = True
        release.set()
        await asyncio.gather(task, return_exceptions=True)

        if interruption is None:
            picker.open.assert_called_once()
        else:
            picker.open.assert_not_called()
            picker.set_content.assert_not_called()
        assert prompt_input._model_catalog_task is None

    asyncio.run(_run())


def test_model_catalog_none_does_not_open_and_allows_retry() -> None:
    async def _run() -> None:
        requests = 0

        async def get_catalog() -> None:
            nonlocal requests
            requests += 1

        prompt_input = _build_model_picker_input(get_catalog)
        for _ in range(2):
            prompt_input._open_model_picker()
            await prompt_input._model_catalog_task
        assert requests == 2
        prompt_input._model_picker.open.assert_not_called()

    asyncio.run(_run())


def test_input_footer_reserves_idle_metadata_row() -> None:
    prompt_input: Any = _build_input("")

    assert prompt_input._get_input_footer_height() == 2
    assert "\n" not in [text for _style, text, *_ in prompt_input._get_input_footer_fragments()]


@pytest.mark.parametrize(
    ("text", "completion", "submit_on_enter", "hint"),
    [("@use", "@user.py", False, "accept"), ("/mod", "/model ", False, "accept"), ("/ne", "/new ", True, "send")],
)
def test_input_footer_matches_enter_action_across_completion_states(
    text: str, completion: str, submit_on_enter: bool, hint: str
) -> None:
    prompt_input: Any = _build_input(text)
    buffer: Any = prompt_input._session.default_buffer
    prompt_input.set_status_lines((_metadata("in 10 · out 2"),))
    original = prompt_input._get_input_footer_fragments()

    buffer.complete_state = CompletionState(buffer.document)
    assert prompt_input._get_input_footer_fragments() == original

    buffer.complete_state = CompletionState(
        buffer.document,
        completions=[_SearchableCompletion(completion, -len(text), FormattedText(), submit_on_enter=submit_on_enter)],
        complete_index=0,
    )
    fragments = prompt_input._get_input_footer_fragments()
    assert prompt_input._get_input_footer_height() == 2
    hint_index = next(index for index, fragment in enumerate(original) if fragment[1] == " · enter to send")
    original[hint_index] = (original[hint_index][0], f" · enter to {hint}")
    assert fragments == original

    buffer.complete_state = None
    assert prompt_input._get_input_footer_fragments()[hint_index][1] == " · enter to send"


def test_input_footer_stays_visible_for_non_completion_text_loading_state() -> None:
    prompt_input: Any = _build_input("hello")
    buffer: Any = prompt_input._session.default_buffer
    buffer.complete_state = SimpleNamespace(completions=[])  # ty: ignore[invalid-assignment]

    rendered = "".join(text for _style, text, *_ in prompt_input._get_input_footer_fragments())

    assert prompt_input._get_input_footer_height() == 2
    assert "test-model" in rendered


def test_completion_panel_uses_cached_items_while_next_results_are_loading() -> None:
    prompt_input: Any = _build_input("@useAg")
    prompt_input._last_completion_panel_completions = (
        Completion(text="@src/hooks/useApiKey.ts ", display="src/hooks/useApiKey.ts"),
        Completion(text="@src/agent/useAgentSkills.ts ", display="src/agent/useAgentSkills.ts"),
    )
    prompt_input._last_completion_panel_context_key = "at"
    buffer: Any = prompt_input._session.default_buffer
    buffer.complete_state = SimpleNamespace(completions=[], complete_index=None)  # ty: ignore[invalid-assignment]

    rendered = "".join(text for _style, text, *_ in prompt_input._get_completion_panel_fragments())

    assert prompt_input._get_completion_panel_height() == 1
    assert "src/agent/useAgentSkills.ts" in rendered
    assert "src/hooks/useApiKey.ts" not in rendered


def test_completion_panel_fuzzy_filters_cached_at_file_items() -> None:
    prompt_input: Any = _build_input("@sauas")
    prompt_input._last_completion_panel_completions = (
        Completion(text="@src/hooks/useApiKey.ts ", display="src/hooks/useApiKey.ts"),
        Completion(text="@src/agent/useAgentSkills.ts ", display="src/agent/useAgentSkills.ts"),
    )
    prompt_input._last_completion_panel_context_key = "at"
    buffer: Any = prompt_input._session.default_buffer
    buffer.complete_state = SimpleNamespace(completions=[], complete_index=None)  # ty: ignore[invalid-assignment]

    rendered = "".join(text for _style, text, *_ in prompt_input._get_completion_panel_fragments())

    assert "src/agent/useAgentSkills.ts" in rendered
    assert "src/hooks/useApiKey.ts" not in rendered


def test_completion_panel_does_not_reuse_cache_across_completion_contexts() -> None:
    prompt_input: Any = _build_input("/use")
    prompt_input._last_completion_panel_completions = (
        Completion(text="@src/agent/useAgentSkills.ts ", display="src/agent/useAgentSkills.ts"),
    )
    prompt_input._last_completion_panel_context_key = "at"
    buffer: Any = prompt_input._session.default_buffer
    buffer.complete_state = SimpleNamespace(completions=[], complete_index=None)  # ty: ignore[invalid-assignment]

    assert prompt_input._get_completion_panel_height() == 1
    assert prompt_input._get_completion_panel_fragments() == []


def test_no_match_survives_empty_completion_state_reset() -> None:
    prompt_input: Any = _build_input("@missing")
    buffer = prompt_input._session.default_buffer
    buffer.complete_state = CompletionState(buffer.document)
    prompt_input._remember_empty_completion(buffer.document)
    buffer.complete_state = None
    prompt_input._select_first_completion_on_open(buffer)

    assert prompt_input._is_completion_panel_visible()
    assert prompt_input._get_completion_panel_height() == 1
    assert prompt_input._get_completion_panel_fragments() == [("class:meta", "  no match")]

    buffer.document = Document("@missing ", cursor_position=9)
    assert not prompt_input._is_completion_panel_visible()
    assert prompt_input._get_completion_panel_height() == 0
    assert prompt_input._get_completion_panel_fragments() == []


def test_no_match_after_real_async_completion_finishes() -> None:
    async def run() -> None:
        prompt_input: Any = _build_input("@missing")
        buffer = Buffer(
            document=Document("@missing", 8),
            completer=_TrackedThreadedCompleter(DummyCompleter(), prompt_input._remember_empty_completion),
        )
        prompt_input._session.default_buffer = buffer
        buffer.on_completions_changed += prompt_input._select_first_completion_on_open

        await buffer._async_completer()

        assert buffer.complete_state is None
        assert prompt_input._is_completion_panel_visible()
        assert prompt_input._get_completion_panel_fragments() == [("class:meta", "  no match")]
        assert prompt_input._get_input_footer_height() == 2

    asyncio.run(run())


def test_cancelled_loading_does_not_leave_no_match() -> None:
    started = Event()
    release = Event()

    class SlowCompleter(Completer):
        def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterator[Completion]:
            started.set()
            release.wait(timeout=5)
            yield Completion("@existing")

    async def run() -> None:
        prompt_input: Any = _build_input("@ex")
        buffer = Buffer(
            document=Document("@ex", 3),
            completer=_TrackedThreadedCompleter(SlowCompleter(), prompt_input._remember_empty_completion),
        )
        prompt_input._session.default_buffer = buffer
        buffer.on_completions_changed += prompt_input._select_first_completion_on_open
        buffer.on_cursor_position_changed += prompt_input._clear_empty_completion
        task = asyncio.create_task(buffer._async_completer())
        try:
            assert await asyncio.to_thread(started.wait, 5)
            assert prompt_input._get_completion_panel_fragments() == []
            buffer.cursor_left()
            buffer.cursor_right()
        finally:
            release.set()
            await task
        assert not prompt_input._is_completion_panel_visible()
        assert prompt_input._empty_completion_document is None

    asyncio.run(run())


@pytest.mark.parametrize("prefix", ["@", "/", "use /"])
@pytest.mark.parametrize("outcome", ["results", "stale-empty", "empty", "escape", "leave", "move"])
@pytest.mark.parametrize("edit", ["backspace", "insert"])
def test_repeated_edits_keep_panel_and_complete_latest_request(
    monkeypatch: pytest.MonkeyPatch, outcome: str, prefix: str, edit: str
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent
    from prompt_toolkit.keys import Keys

    started = Event()
    release = Event()
    latest_started = Event()
    latest_release = Event()
    requests: list[str] = []
    initial, blocked, intermediate, latest = (
        ("abcd", "abc", "ab", "a") if edit == "backspace" else ("a", "ab", "abc", "abcd")
    )
    latest_label = "another.py" if edit == "backspace" else "abcde.py"

    class SlowCompleter(Completer):
        def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterator[Completion]:
            requests.append(document.text)
            if document.text == f"{prefix}{blocked}":
                started.set()
                release.wait(timeout=5)
                if outcome == "stale-empty":
                    return
            elif document.text == f"{prefix}{latest}":
                latest_started.set()
                latest_release.wait(timeout=5)
                if outcome == "empty":
                    return
                yield Completion(f"@{latest_label} ", display=latest_label, start_position=-len(document.text))
            yield Completion("@abcd.py ", display="abcd.py", start_position=-len(document.text))

    monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.create_repl_completer", lambda **_kwargs: SlowCompleter())

    async def run() -> None:
        async def eventually(predicate: Callable[[], bool]) -> None:
            async with asyncio.timeout(5):
                while not predicate():
                    await asyncio.sleep(0.001)

        with create_app_session(input=DummyInput(), output=DummyOutput()):
            prompt = PromptToolkitInput()
            buffer = prompt._session.default_buffer
            app = prompt._session.app
            bindings = app.key_bindings
            assert bindings is not None

            def press(key: Keys) -> None:
                binding = next(
                    binding for binding in reversed(bindings.get_bindings_for_keys((key,))) if binding.filter()
                )
                binding.handler(cast(KeyPressEvent, SimpleNamespace(current_buffer=buffer)))

            with set_app(app):
                try:
                    buffer.document = Document(f"{prefix}{initial}", len(prefix) + len(initial))
                    await buffer._async_completer()
                    assert "abcd.py" in str(prompt._get_completion_panel_fragments())
                    if edit == "backspace":
                        press(Keys.ControlH)
                    else:
                        buffer.insert_text("b")
                    assert await asyncio.to_thread(started.wait, 5)
                    for fragment in (intermediate, latest):
                        if edit == "backspace":
                            press(Keys.ControlH)
                        else:
                            buffer.insert_text(fragment[-1])
                        await asyncio.sleep(0)
                        assert buffer.text == f"{prefix}{fragment}"
                        assert prompt._is_completion_panel_visible()
                        assert prompt._get_completion_panel_height() > 0
                        assert "abcd.py" in str(prompt._get_completion_panel_fragments())

                    if outcome == "escape":
                        press(Keys.Escape)
                    elif outcome == "leave":
                        buffer.insert_text(" ")
                    elif outcome == "move":
                        buffer.cursor_left()
                        buffer.cursor_right()

                    release.set()
                    if outcome in ("results", "stale-empty", "empty"):
                        assert await asyncio.to_thread(latest_started.wait, 5)
                        assert prompt._is_completion_panel_visible()
                        assert "abcd.py" in str(prompt._get_completion_panel_fragments())
                        latest_release.set()
                        if outcome == "empty":
                            await eventually(lambda: prompt._empty_completion_document == buffer.document)
                            assert prompt._get_completion_panel_fragments() == [("class:meta", "  no match")]
                        else:
                            await eventually(lambda: latest_label in str(prompt._get_completion_panel_fragments()))
                        assert requests == [f"{prefix}{initial}", f"{prefix}{blocked}", f"{prefix}{latest}"]
                    else:
                        await eventually(lambda: not app._background_tasks)
                        assert not prompt._is_completion_panel_visible()
                        assert not latest_started.is_set()
                finally:
                    release.set()
                    latest_release.set()
                    await app.cancel_and_wait_for_background_tasks()

    asyncio.run(run())


@pytest.mark.parametrize("cancel", ["move", "escape"])
def test_queued_completion_retry_checks_cancellation_before_starting(
    monkeypatch: pytest.MonkeyPatch, cancel: str
) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent
    from prompt_toolkit.keys import Keys

    monkeypatch.setattr(
        "klaude_code.tui.input.prompt_toolkit.create_repl_completer", lambda **_kwargs: DummyCompleter()
    )

    async def run() -> None:
        with create_app_session(input=DummyInput(), output=DummyOutput()):
            prompt = PromptToolkitInput()
            buffer = prompt._session.default_buffer
            app = prompt._session.app
            with set_app(app):
                try:
                    buffer.document = Document("@ab", 3)
                    prompt._pending_completion_document = buffer.document
                    prompt._completion_finished(Document("@abc", 4), True)
                    assert prompt._is_completion_panel_visible()

                    if cancel == "move":
                        buffer.cursor_left()
                    else:
                        assert app.key_bindings is not None
                        binding = next(
                            binding
                            for binding in reversed(app.key_bindings.get_bindings_for_keys((Keys.Escape,)))
                            if binding.filter()
                        )
                        binding.handler(cast(KeyPressEvent, SimpleNamespace(current_buffer=buffer)))
                    assert not prompt._is_completion_panel_visible()

                    await asyncio.gather(*app._background_tasks, return_exceptions=True)
                    await asyncio.sleep(0)
                    assert not prompt._is_completion_panel_visible()
                    assert buffer.complete_state is None
                    assert prompt._empty_completion_document is None
                finally:
                    await app.cancel_and_wait_for_background_tasks()

    asyncio.run(run())


def test_retyping_cancelled_document_restarts_completion(monkeypatch: pytest.MonkeyPatch) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.key_binding.key_processor import KeyPressEvent
    from prompt_toolkit.keys import Keys

    started = Event()
    release = Event()
    requests: list[str] = []

    class SlowCompleter(Completer):
        def get_completions(self, document: Document, complete_event: CompleteEvent) -> Iterator[Completion]:
            requests.append(document.text)
            if len(requests) == 1:
                started.set()
                release.wait(timeout=5)
            yield Completion("@abcd.py ", display="abcd.py", start_position=-len(document.text))

    monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.create_repl_completer", lambda **_kwargs: SlowCompleter())

    async def run() -> None:
        with create_app_session(input=DummyInput(), output=DummyOutput()):
            prompt = PromptToolkitInput()
            buffer = prompt._session.default_buffer
            app = prompt._session.app
            with set_app(app):
                try:
                    buffer.insert_text("@ab")
                    assert await asyncio.to_thread(started.wait, 5)
                    assert app.key_bindings is not None
                    binding = next(
                        binding
                        for binding in reversed(app.key_bindings.get_bindings_for_keys((Keys.Escape,)))
                        if binding.filter()
                    )
                    binding.handler(cast(KeyPressEvent, SimpleNamespace(current_buffer=buffer)))
                    buffer.delete_before_cursor()
                    buffer.insert_text("b")
                    assert prompt._completion_task is not None
                    await asyncio.wait_for(asyncio.shield(prompt._completion_task), 1)
                    assert requests == ["@ab"]
                    release.set()

                    async with asyncio.timeout(5):
                        while app._background_tasks:
                            await asyncio.sleep(0.001)
                    assert requests == ["@ab", "@ab"]
                    assert prompt._is_completion_panel_visible()
                    assert "abcd.py" in str(prompt._get_completion_panel_fragments())
                finally:
                    release.set()
                    await app.cancel_and_wait_for_background_tasks()

    asyncio.run(run())


def test_input_height_estimate_counts_soft_wrapped_lines() -> None:
    prompt_input = _build_input("x" * 20)
    prompt_input._prompt_text = "❯ "

    assert prompt_input._estimate_input_visual_rows(columns=8) == 4


def test_input_height_estimate_counts_newlines_and_soft_wraps() -> None:
    prompt_input = _build_input("short\n" + "x" * 13)
    prompt_input._prompt_text = "❯ "

    assert prompt_input._estimate_input_visual_rows(columns=8) == 4


@pytest.mark.parametrize(("columns", "expected_rows"), [(40, 3), (80, 2), (120, 1)])
@pytest.mark.parametrize("suggestion", ["x" * 80, "提" * 40])
def test_input_height_grows_with_suggestion_and_hint(columns: int, expected_rows: int, suggestion: str) -> None:
    prompt_input = _build_input("")
    prompt_input._prompt_text = "❯ "
    prompt_input.set_prompt_suggestion(suggestion)
    output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=24, columns=columns))

    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=output)):
        assert prompt_input._estimate_input_visual_rows(columns) == expected_rows

        prompt_input.set_prompt_suggestion(None)
        assert prompt_input._estimate_input_visual_rows(columns) == 1


@pytest.mark.parametrize(("text", "running"), [("my own draft", False), ("", True)])
def test_hidden_suggestion_does_not_increase_input_height(text: str, running: bool) -> None:
    prompt_input = _build_input(text)
    prompt_input._agent_running = running
    prompt_input.set_prompt_suggestion("x" * 200)

    assert prompt_input._estimate_input_visual_rows(columns=80) == 1


def test_long_chinese_suggestion_renders_fully_at_odd_column_width(monkeypatch: pytest.MonkeyPatch) -> None:
    prompt_input: Any = _build_input("")
    prompt_input._prompt_text = "❯ "
    prompt_input.set_prompt_suggestion("提" * 109)
    output = DummyOutput()
    monkeypatch.setattr(output, "get_size", lambda: Size(rows=24, columns=81))
    prompt_input._session = PromptSession(
        "❯ ",
        multiline=True,
        prompt_continuation="  ",
        placeholder=prompt_input._build_placeholder,
        input=DummyInput(),
        output=output,
    )
    app = prompt_input._session.app
    window = next(
        window
        for window in app.layout.find_all_windows()
        if isinstance(window.content, BufferControl) and window.content.buffer is prompt_input._session.default_buffer
    )

    async def run() -> None:
        with set_app(app):
            try:
                prompt_input._patch_prompt_height_for_overlays()
                height = to_dimension(window.height).preferred
                assert height == 4
                screen = Screen()
                window.write_to_screen(
                    screen,
                    MouseHandlers(),
                    WritePosition(xpos=0, ypos=0, width=81, height=height),
                    parent_style="",
                    erase_bg=True,
                    z_index=None,
                )

                rendered = "".join(screen.data_buffer[row][col].char for row in range(height) for col in range(81))
                assert rendered.count("提") == 109
                assert rendered.rstrip().endswith("]")
            finally:
                await app.cancel_and_wait_for_background_tasks()

    asyncio.run(run())


def test_input_window_max_height_accounts_for_bottom_layout() -> None:
    prompt_input = _build_input("\n".join(str(i) for i in range(50)))
    prompt_input.set_stream_lines(("live 1", "live 2", "live 3"))
    prompt_input.set_status_lines((_status("Loading…"), _metadata("in 12 · cache 3k")))
    prompt_input.set_pending_messages(("first queued", "second queued"))

    # bar rows: gap 1 + status 1 + stream 3 + queue 4 = 9;
    # plus input rules 2, footer 2, safety margin → 10 rows left for input.
    assert prompt_input._get_max_input_window_rows(24) == 10


def test_input_window_max_height_keeps_minimum_row_on_tiny_terminal() -> None:
    prompt_input = _build_input("\n".join(str(i) for i in range(50)))
    prompt_input.set_stream_lines(("live 1", "live 2", "live 3"))
    prompt_input.set_status_lines((_status("Loading…"), _metadata("in 12 · cache 3k")))
    prompt_input.set_pending_messages(("first queued", "second queued"))

    assert prompt_input._get_max_input_window_rows(8) == 1


def test_picker_reserved_rows_count_bottom_layout_and_input() -> None:
    prompt_input: Any = _build_input("")

    output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=20, columns=80))
    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=output)):
        # bar 2 (spacer + status) + rules 2 + footer 2 + input 1.
        assert prompt_input._get_picker_reserved_rows() == 7


def test_picker_reserved_rows_grow_with_multiline_input() -> None:
    prompt_input: Any = _build_input("one\ntwo\nthree")

    output = SimpleNamespace(get_size=lambda: SimpleNamespace(rows=20, columns=80))
    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=output)):
        assert prompt_input._get_picker_reserved_rows() == 9


def test_input_footer_renders_metadata_below_context_line() -> None:
    prompt_input: Any = _build_input("")
    prompt_input._agent_running = True
    prompt_input.set_status_lines(
        (_status("Loading…"), _metadata("in 15.3k · cache 28.2k")),
        separator_text="11s · esc to interrupt",
    )

    assert prompt_input._get_input_footer_height() == 3
    fragments = prompt_input._get_input_footer_fragments()
    assert ("class:meta", "11s · esc to interrupt") in fragments
    assert fragments[-2:] == [("", "\n"), ("class:metadata.footer", "  in 15.3k · cache 28.2k")]


def test_renderer_status_sink_separates_interrupt_hint() -> None:
    updates: list[tuple[tuple[PromptStatusLine, ...], str | None]] = []
    renderer = TUICommandRenderer(status_sink=lambda lines, separator_text: updates.append((lines, separator_text)))
    elapsed = SimpleNamespace(text="1m51s")

    renderer.set_prompt_status_active(True)
    renderer.spinner_start()
    renderer.spinner_update(
        Text("in 12 · cache 3k"),
        (SpinnerStatusLine(text=Text("Loading…")),),
        separator_text=DynamicSeparatorText(lambda: f"{elapsed.text} · esc to interrupt"),
    )

    lines, separator_text = updates[-1]
    assert [(line.text, line.kind) for line in lines] == [
        ("Loading…", "status"),
        ("in 12 · cache 3k", "metadata"),
    ]
    assert all("esc to interrupt" not in line.text for line in lines)
    assert separator_text == "1m51s · esc to interrupt"

    elapsed.text = "1m52s"
    renderer.refresh_prompt_status()
    assert updates[-1][1] == "1m52s · esc to interrupt"


@pytest.mark.parametrize("collapsed", [False, True])
def test_sub_agent_status_line_keeps_spinner_and_identity_fragments(collapsed: bool) -> None:
    bottom_bar = PromptBottomBar(invalidate=lambda: None, available_rows=lambda: 3 if collapsed else None)
    body = (("fg:#55aaff bold", "Finder"), ("class:meta", " · Thinking… · 2s"))
    hidden_lines = (PromptStatusLine("  ● Reviewer · Done", show_spinner=False),) if collapsed else ()
    bottom_bar.set_status_lines(
        (
            *hidden_lines,
            PromptStatusLine(
                "  ● Finder · Thinking… · 2s",
                fragments=body,
                show_spinner=False,
                inline_spinner=True,
            ),
        )
    )

    assert bottom_bar._get_status_fragments() == []
    for frame in (0, 1):
        bottom_bar._status_spinner_frame = frame
        fragments = bottom_bar._get_status_tail_fragments()
        if collapsed:
            assert fragments[0] == ("class:meta", "… 1 more · ")
            fragments = fragments[1:]
        _assert_status_spinner(fragments, frame, inline=True)
        assert fragments[1:] == list(body)


def test_collapsed_side_question_status_keeps_spinner() -> None:
    bottom_bar = PromptBottomBar(invalidate=lambda: None, available_rows=lambda: 3)
    bottom_bar.set_status_lines(
        (
            PromptStatusLine("  ● Finder · Thinking…", show_spinner=False, inline_spinner=True),
            PromptStatusLine("Asking aside…"),
        )
    )

    prefix, *status = bottom_bar._get_status_tail_fragments()
    assert prefix == ("class:meta", "… 1 more · ")
    _assert_status_spinner(status)
    assert status[1:] == [("class:meta", "Asking aside…")]


def test_expanded_child_clock_refreshes_without_animating() -> None:
    async def _scenario() -> None:
        refreshed = asyncio.Event()
        bar = PromptBottomBar(invalidate=lambda: None, refresh_status=refreshed.set)
        with patch("klaude_code.tui.input.prompt_status_bar.stdout_writable", return_value=True):
            bar.set_status_lines(
                (PromptStatusLine("Finder · Thinking… · 0s", show_spinner=False, refresh_elapsed=True),)
            )
            try:
                await asyncio.wait_for(refreshed.wait(), timeout=3)
                assert bar._get_status_tail_fragments() == [("class:meta", "Finder · Thinking… · 0s")]
            finally:
                bar.stop()

    asyncio.run(_scenario())


def test_interrupt_handler_invalidates_running_separator() -> None:
    invalidations = SimpleNamespace(count=0)
    prompt_input: Any = _build_input("", invalidations=invalidations)

    prompt_input.set_interrupt_handler(lambda: None)
    prompt_input.set_interrupt_handler(prompt_input._request_interrupt)
    prompt_input.set_interrupt_handler(None)

    assert invalidations.count == 2


def test_stream_lines_render_directly_below_status() -> None:
    prompt_input = _build_input("")

    prompt_input.set_stream_lines(("  line one", "  line two"))

    bar = prompt_input._bottom_bar
    assert bar._stream_lines == ("  line one", "  line two")
    assert bar._get_stream_fragments() == [
        ("class:tool.result", "  line one"),
        ("", "\n"),
        ("class:tool.result", "  line two"),
    ]
    # gap 1 + status 1 + 2 stream lines.
    assert bar.reserved_layout_rows() == 4


def test_bashing_status_does_not_reserve_stream_window() -> None:
    prompt_input = _build_input("")

    prompt_input.set_status_lines((_status("Bashing…"),))

    bar = prompt_input._bottom_bar
    assert len(bar._stream_lines) == 0
    assert bar.reserved_layout_rows() == 2


def test_stream_lines_truncate_to_terminal_width_with_ellipsis() -> None:
    prompt_input = _build_input("")
    prompt_input.set_stream_lines(("short", "12345678901", "你好abcdefghi"))

    output = SimpleNamespace(get_size=lambda: SimpleNamespace(columns=10))
    with patch("klaude_code.tui.input.prompt_status_bar.get_app", return_value=SimpleNamespace(output=output)):
        assert prompt_input._bottom_bar._get_stream_fragments() == [
            ("class:tool.result", "short"),
            ("", "\n"),
            ("class:tool.result", "123456789…"),
            ("", "\n"),
            ("class:tool.result", "你好abcde…"),
        ]


def test_stream_height_tracks_content_without_accumulating_blank_rows() -> None:
    """The outer bottom alignment owns stability, not per-stream blank rows."""
    invalidations = SimpleNamespace(count=0)
    prompt_input = _build_input("", invalidations=invalidations)
    bar = prompt_input._bottom_bar

    prompt_input.set_stream_lines(("a", "b", "c"))
    assert len(bar._stream_lines) == 3
    base_invalidations = invalidations.count

    # Shrinking content releases the unused rows immediately.
    prompt_input.set_stream_lines(("x",))
    assert len(bar._stream_lines) == 1
    assert bar._stream_lines == ("x",)

    # Empty content does not leave a reserved blank block.
    prompt_input.set_stream_lines(())
    assert len(bar._stream_lines) == 0
    assert bar._stream_lines == ()

    # Growth uses the new content height.
    prompt_input.set_stream_lines(("a", "b", "c", "d", "e"))
    assert len(bar._stream_lines) == 5

    # Each of the four state changes above invalidated once.
    assert invalidations.count - base_invalidations == 3


def test_stream_lines_end_of_stream_collapses_reserved() -> None:
    prompt_input = _build_input("")
    bar = prompt_input._bottom_bar

    prompt_input.set_stream_lines(("a", "b", "c"))
    assert len(bar._stream_lines) == 3

    # End-of-stream collapses immediately.
    prompt_input.set_stream_lines((), end_of_stream=True)
    assert len(bar._stream_lines) == 0
    assert bar._stream_lines == ()


def test_new_stream_after_ended_stream_resets_high_water() -> None:
    async def _scenario() -> None:
        prompt_input = _build_input("")
        bar = prompt_input._bottom_bar

        prompt_input.set_stream_lines(("a", "b", "c"))
        assert len(bar._stream_lines) == 3

        prompt_input.set_stream_lines((), end_of_stream=True)
        assert len(bar._stream_lines) == 0

        # A fresh stream does not inherit the ended stream's reservation.
        prompt_input.set_stream_lines(("d",))
        assert len(bar._stream_lines) == 1
        assert bar._stream_lines == ("d",)

    asyncio.run(_scenario())


def test_status_spinner_prefixes_each_status_line_but_not_metadata() -> None:
    prompt_input = _build_input("")

    prompt_input.set_status_lines(
        (
            _status("Finding: session"),
            _status("Thinking…"),
            _metadata("in 12 · cache 3k"),
            _metadata("↑104.8k ◎390.1k ↓5.5k ∵404 · 77.7k/272k (28.6%) · $0.8975"),
        ),
        separator_text="0s · esc to interrupt",
    )

    bar = prompt_input._bottom_bar
    for frame, glyph in enumerate(STATUS_SPINNER_FRAMES):
        bar._status_spinner_frame = frame
        fragments = bar._get_status_fragments()
        _assert_status_spinner(fragments, frame)
        assert fragments[1:] == [
            ("class:meta", "Finding: session"),
            ("", "\n"),
            ("class:meta", f"{glyph} "),
            ("class:meta", "Thinking…"),
        ]
    assert bar.metadata_footer_lines == (
        "in 12 · cache 3k",
        "↑104.8k ◎390.1k ↓5.5k ∵404 · 77.7k/272k (28.6%) · $0.8975",
    )
    assert bar._running_separator_label == "0s · esc to interrupt"


def test_status_spinner_does_not_prefix_wrapped_token_metadata() -> None:
    prompt_input = _build_input("")
    prompt_input._bottom_bar._status_spinner_frame = 4

    prompt_input.set_status_lines(
        (
            _status("Loading…"),
            _metadata("in 18.2k · cache 33.8k · out 1.1k · thought 89 · 26.7k/272k (9.8%) · cost $0.1430 · 7"),
        )
    )

    fragments = prompt_input._bottom_bar._get_status_fragments()
    _assert_status_spinner(fragments, 4)
    assert fragments[1:] == [("class:meta", "Loading…")]
    assert prompt_input._bottom_bar.metadata_footer_lines == (
        "in 18.2k · cache 33.8k · out 1.1k · thought 89 · 26.7k/272k (9.8%) · cost $0.1430 · 7",
    )


def test_status_metadata_kind_controls_spinner_prefix() -> None:
    prompt_input = _build_input("")
    prompt_input._bottom_bar._status_spinner_frame = 2

    prompt_input.set_status_lines((_status("Loading…"), _metadata("not token-shaped metadata")))

    fragments = prompt_input._bottom_bar._get_status_fragments()
    _assert_status_spinner(fragments, 2)
    assert fragments[1:] == [("class:meta", "Loading…")]
    assert prompt_input._bottom_bar.metadata_footer_lines == ("not token-shaped metadata",)


def test_pending_messages_render_above_prompt() -> None:
    prompt_input = _build_input("")

    prompt_input.set_pending_messages(("first queued", "second\nqueued"))

    bar = prompt_input._bottom_bar
    assert bar._pending_messages == ("first queued", "second\nqueued")
    # gap 1 + status 1 + queue spacer 1 + queue header 1 + 2 messages;
    # no trailing blank between the queue and the input rule.
    assert bar.reserved_layout_rows() == 6
    assert bar._get_pending_message_fragments() == [
        ("class:meta", "  Next step: 2 · ↑ to edit"),
        ("", "\n"),
        ("class:meta", "    1. "),
        ("class:user.input", "first queued"),
        ("", "\n"),
        ("class:meta", "    2. "),
        ("class:user.input", "second queued"),
    ]


@pytest.mark.parametrize(("budget", "visible"), [(2, 0), (5, 1), (8, 3)])
def test_follow_up_and_steering_share_queue_budget(budget: int, visible: int) -> None:
    bar = PromptBottomBar(invalidate=lambda: None, available_rows=lambda: budget)
    bar.set_pending_messages(("steer now",))
    bar.set_pending_follow_ups(("follow later", "another follow-up"))
    rendered = "".join(text for _style, text, *_ in bar._get_pending_message_fragments())
    assert "Next step: 1 · Task end: 2" in rendered
    assert "↑ to edit" in rendered
    assert bar.reserved_layout_rows() <= budget
    assert len(rendered.splitlines()) <= bar._layout().queue
    omitted = 3 - visible
    if omitted:
        assert f"{omitted} more" in rendered
    assert ("── task end ──" in rendered) == (visible == 3)
    if visible >= 1:
        assert "steer now" in rendered
    if visible == 3:
        assert "follow later" in rendered and "another follow-up" in rendered

    bar.set_pending_messages(())
    assert bar.has_pending_messages
    rendered = "".join(text for _style, text, *_ in bar._get_pending_message_fragments())
    assert "Task end: 2" in rendered
    assert "↑ to edit" in rendered
    assert "── task end ──" not in rendered
    bar.set_pending_follow_ups(())
    assert not bar.has_pending_messages


def test_queue_places_task_end_divider_between_steering_and_follow_up() -> None:
    bar = PromptBottomBar(invalidate=lambda: None)
    bar.set_pending_messages(("first steer msg",))
    bar.set_pending_follow_ups(("second follow msg",))

    rendered = "".join(text for _style, text, *_ in bar._get_pending_message_fragments())

    assert "Next step: 1 · Task end: 1" in rendered
    assert rendered.index("    1. ") < rendered.index("    ── task end ──") < rendered.index("    2. ")
    assert rendered.index("first steer msg") < rendered.index("second follow msg")


def test_pending_message_preview_truncates_to_one_row() -> None:
    bar = PromptBottomBar(invalidate=lambda: None)
    bar.set_pending_messages(("x" * 200,))

    fragments = bar._get_pending_message_fragments()

    prefix = "    1. "
    assert fragments[2] == ("class:meta", prefix)
    preview = fragments[3][1]
    assert preview.endswith("…")
    assert len(prefix) + len(preview) <= 80


def test_narrow_queue_header_keeps_hidden_count(monkeypatch: pytest.MonkeyPatch) -> None:
    import klaude_code.tui.input.prompt_status_bar as module

    monkeypatch.setattr(module, "_available_columns", lambda: 40)
    bar = PromptBottomBar(invalidate=lambda: None, available_rows=lambda: 4)
    bar.set_pending_messages(("first", "second"))
    bar.set_pending_follow_ups(("third",))

    rendered = "".join(text for _style, text, *_ in bar._get_pending_message_fragments())

    # The hint is the part a narrow terminal may drop; the count must survive.
    assert "· 3 more" in rendered
    assert "to edit" not in rendered


def test_merge_dequeued_messages_keeps_queue_before_current_editor_text() -> None:
    merged = merge_dequeued_messages(("first", "second"), "current")
    assert merged == "first\n\nsecond\n\ncurrent"
    assert split_queued_message_edit_text(merged) == (merged,)
    assert merge_dequeued_messages(("first", ""), "") == "first"


def test_split_queued_message_edit_text_uses_separator_lines() -> None:
    assert split_queued_message_edit_text("first\n---\nsecond edited") == ("first", "second edited")
    assert split_queued_message_edit_text("first\n --- split --- \nsecond edited") == ("first", "second edited")
    assert split_queued_message_edit_text("ordinary --- text") == ("ordinary --- text",)


def test_external_input_pause_waits_until_resume() -> None:
    async def _run() -> None:
        prompt_input = _build_input("")

        resume = await prompt_input.pause_for_external_input()

        assert prompt_input._external_input_pause_count == 1
        assert not prompt_input._external_input_resume_event.is_set()

        resume()

        assert prompt_input._external_input_pause_count == 0
        assert prompt_input._external_input_resume_event.is_set()

    asyncio.run(_run())


def test_paste_aware_history_stores_file_reference(tmp_path) -> None:
    paste_text = "x" * 2000
    marker = store_paste(paste_text, tmp_path)
    assert marker is not None
    paste_file = next(path for path in tmp_path.iterdir() if path.name.startswith("paste-")).resolve()
    expected = (
        "prefix \n<system-reminder>The user pasted a large text block. "
        f"It was saved to {paste_file}. Use the Read tool to inspect it.</system-reminder>\n suffix"
    )
    history_path = tmp_path / "input_history.txt"

    history = _PasteAwareFileHistory(str(history_path))
    history.append_string(f"prefix {marker} suffix")

    assert history.get_strings() == [expected]
    assert list(_PasteAwareFileHistory(str(history_path)).load_history_strings()) == [expected]
    assert marker not in history_path.read_text(encoding="utf-8")
    assert expand_paste_markers(marker) == expected.removeprefix("prefix ").removesuffix(" suffix")


@pytest.mark.parametrize("columns, rows", [(40, 16), (80, 24), (120, 40)])
def test_bottom_layout_keeps_editor_at_bottom_when_status_shrinks(
    monkeypatch: pytest.MonkeyPatch, columns: int, rows: int
) -> None:
    from prompt_toolkit.application import Application
    from prompt_toolkit.application.current import set_app
    from prompt_toolkit.buffer import Buffer
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.layout import Layout
    from prompt_toolkit.layout.containers import Window
    from prompt_toolkit.layout.mouse_handlers import MouseHandlers
    from prompt_toolkit.layout.screen import Screen, WritePosition
    from prompt_toolkit.output import DummyOutput

    prompt: Any = _build_input("")
    buffer = Buffer()
    monkeypatch.setattr(buffer, "load_history_if_not_yet_loaded", lambda: None)
    editor = Window(BufferControl(buffer=buffer), height=1, dont_extend_height=True)
    app: Application[None] = Application(layout=Layout(editor), input=DummyInput(), output=DummyOutput())
    monkeypatch.setattr(prompt, "_session", SimpleNamespace(app=app, default_buffer=buffer))
    monkeypatch.setattr(prompt, "_get_input_footer_fragments", lambda: [("", "FOOTER")])
    monkeypatch.setattr(prompt, "_get_input_footer_height", lambda: 1)
    monkeypatch.setattr(prompt, "_is_completion_panel_visible", lambda: False)
    prompt._install_bottom_windows()

    def editor_row() -> int:
        with set_app(app):
            screen = Screen()
            app.layout.container.write_to_screen(
                screen, MouseHandlers(), WritePosition(0, 0, columns, rows), "", True, None
            )
            return screen.visible_windows_to_write_positions[editor].ypos

    prompt.set_status_lines(tuple(_status(f"agent {i}") for i in range(6)))
    before = editor_row()
    prompt.set_status_lines((_status("Loading…"),))
    after = editor_row()
    assert (before, after) == (rows - 3, rows - 3)
    # Stream shrink/end and queued input removal must not move the editor either.
    prompt.set_stream_lines(("one", "two", "three"))
    assert editor_row() == rows - 3
    prompt.set_stream_lines(("one",))
    assert editor_row() == rows - 3
    prompt.set_stream_lines((), end_of_stream=True)
    assert editor_row() == rows - 3
    prompt._bottom_bar.set_pending_messages(("queued follow-up",))
    assert editor_row() == rows - 3
    prompt._bottom_bar.set_pending_messages(())
    prompt.set_status_lines(())
    assert editor_row() == rows - 3


def test_real_prompt_renderer_keeps_footer_pinned_across_scrollback_and_resize(monkeypatch: pytest.MonkeyPatch) -> None:
    from prompt_toolkit.application.current import create_app_session, set_app
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.output import DummyOutput

    import klaude_code.tui.input.prompt_toolkit as module

    output = DummyOutput()
    size = Size(rows=24, columns=80)
    monkeypatch.setattr(output, "get_size", lambda: size)
    monkeypatch.setattr(module, "install_renderer_flush_guard", lambda _: None)
    monkeypatch.setattr(PromptToolkitInput, "_get_input_footer_fragments", lambda self: [("", "FOOTER")])
    monkeypatch.setattr(PromptToolkitInput, "_get_input_footer_height", lambda self: 1)
    with create_app_session(input=DummyInput(), output=output):
        prompt = PromptToolkitInput()
    app = prompt._session.app
    monkeypatch.setattr(prompt._session.default_buffer, "load_history_if_not_yet_loaded", lambda: None)
    monkeypatch.setattr(prompt, "_get_input_footer_fragments", lambda: [("", "FOOTER")])
    monkeypatch.setattr(prompt, "_get_input_footer_height", lambda: 1)

    def footer_row(origin: int) -> int:
        with set_app(app):
            app.renderer.render(app, app.layout)
            screen = app.renderer._last_screen
            assert screen is not None
            matches = [
                row
                for row, cells in screen.data_buffer.items()
                if "FOOTER" in "".join(cells[col].char for col in range(size.columns))
            ]
            assert len(matches) == 1
            return origin + matches[0]

    try:
        origin = 9
        app.renderer.report_absolute_cursor_row(origin + 1)
        prompt.set_status_lines(tuple(_status(f"agent {i}") for i in range(6)))
        assert footer_row(origin) == 23
        prompt.set_status_lines((_status("Loading…"),))
        assert footer_row(origin) == 23
        # The terminal writer erases the old UI, writes a result, obtains a new
        # cursor position, and redraws using the reduced available region.
        app.renderer.erase()
        origin += 1
        app.renderer.report_absolute_cursor_row(origin + 1)
        assert footer_row(origin) == 23
        prompt.set_stream_lines(("tail one", "tail two", "tail three"))
        assert footer_row(origin) == 23
        prompt.set_stream_lines((), end_of_stream=True)
        assert footer_row(origin) == 23
        size = Size(rows=30, columns=60)
        app.renderer.reset()
        app.renderer.report_absolute_cursor_row(origin + 1)
        assert footer_row(origin) == 29
    finally:
        prompt._bottom_bar.stop()


def test_real_prompt_renderer_prioritizes_model_footer_on_resize(monkeypatch: pytest.MonkeyPatch) -> None:
    import klaude_code.tui.input.prompt_toolkit as module

    output = DummyOutput()
    columns = 132
    monkeypatch.setattr(output, "get_size", lambda: Size(rows=24, columns=columns))
    monkeypatch.setattr(module, "install_renderer_flush_guard", lambda _: None)
    monkeypatch.setattr(module, "active_work_dir", lambda: Path("/work/很长的工作目录"))
    monkeypatch.setattr(
        module, "_get_git_info_cached", lambda: ("long-organization/项目引擎", "feature/very-long-branch-name")
    )
    with create_app_session(input=DummyInput(), output=output):
        prompt = PromptToolkitInput(
            get_session_info=lambda: SessionInfoSnapshot(
                active_model_name="active-model",
                model_config_name="stored-model",
                provider_name="raw-provider",
                model_label="模型-Pro",
                provider_label="网关",
                effort="high",
                speed="fast",
            ),
        )
    app = prompt._session.app
    monkeypatch.setattr(prompt._session.default_buffer, "load_history_if_not_yet_loaded", lambda: None)
    prompt.set_status_lines((_metadata("ok"),))
    model_info = "模型-Pro high fast via 网关"
    wide = (
        f"  long-organization/项目引擎 [很长的工作目录] (feature/very-long-branch-name) > {model_info} · enter to send"
    )

    try:
        with set_app(app):
            app.renderer.report_absolute_cursor_row(1)
            for columns, expected in [
                (132, wide),
                (74, f"  long-organization/项目引擎 > {model_info} · enter to send"),
                (53, f"  项目… > {model_info} · enter to send"),
                (29, f"  {model_info}"),
                (19, "  模型-Pro via 网关"),
                (8, "  模型-…"),
                (4, "  模"),
                (132, wide),
            ]:
                app.render_counter += 1
                app.renderer.render(app, app.layout)
                screen = app.renderer._last_screen
                assert screen is not None
                lines = [
                    "".join(screen.data_buffer[row][col].char for col in range(columns)).rstrip()
                    for row in range(screen.height)
                ]
                assert lines[-3:] == ["─" * columns, expected, "  ok"]
    finally:
        prompt._bottom_bar.stop()


def test_real_prompt_renderer_keeps_running_hint_as_elapsed_grows(monkeypatch: pytest.MonkeyPatch) -> None:
    import klaude_code.tui.input.prompt_toolkit as module

    output = DummyOutput()
    columns = 132
    monkeypatch.setattr(output, "get_size", lambda: Size(rows=24, columns=columns))
    monkeypatch.setattr(module, "install_renderer_flush_guard", lambda _: None)
    monkeypatch.setattr(module, "active_work_dir", lambda: Path("/work/repo"))
    monkeypatch.setattr(module, "_get_git_info_cached", lambda: ("repo", "main"))
    model = "Claude Sonnet 5.5"
    model_info = f"{model} high via Anthropic"
    with create_app_session(input=DummyInput(), output=output):
        prompt = PromptToolkitInput(
            get_session_info=lambda: SessionInfoSnapshot(
                active_model_name="claude-sonnet-5-5",
                model_label=model,
                provider_label="Anthropic",
                effort="high",
            ),
        )
    app = prompt._session.app
    monkeypatch.setattr(prompt._session.default_buffer, "load_history_if_not_yet_loaded", lambda: None)
    prompt.set_agent_running(True)

    try:
        with set_app(app):
            app.renderer.report_absolute_cursor_row(1)
            for columns, elapsed, expected in [
                (132, "9s", f"  repo (main) > {model_info} · 9s · esc to interrupt"),
                (62, "9s", f"  {model_info} · 9s · esc to interrupt"),
                (62, "10s", f"  {model} via Anthropic · 10s · esc to interrupt"),
                (31, "10s", f"  {model} · 10s · esc"),
                (11, "10s", "  10s · esc"),
                (132, "10s", f"  repo (main) > {model_info} · 10s · esc to interrupt"),
            ]:
                prompt.set_status_lines((_status("Loading…"),), separator_text=f"{elapsed} · esc to interrupt")
                app.render_counter += 1
                app.renderer.render(app, app.layout)
                screen = app.renderer._last_screen
                assert screen is not None
                lines = [
                    "".join(screen.data_buffer[row][col].char for col in range(columns)).rstrip()
                    for row in range(screen.height)
                ]
                footer_row = max(row for row, line in enumerate(lines) if line == "─" * columns) + 1
                assert lines[footer_row] == expected
    finally:
        prompt._bottom_bar.stop()


@pytest.mark.parametrize("draft", ["", "\n".join(f"draft {i}" for i in range(60))])
def test_24_row_renderer_keeps_editor_with_large_status_and_queue(monkeypatch: pytest.MonkeyPatch, draft: str) -> None:
    from prompt_toolkit.application.current import create_app_session, set_app
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.output import DummyOutput

    import klaude_code.tui.input.prompt_toolkit as module

    output = DummyOutput()
    monkeypatch.setattr(output, "get_size", lambda: Size(rows=24, columns=80))
    monkeypatch.setattr(module, "install_renderer_flush_guard", lambda _: None)
    with create_app_session(input=DummyInput(), output=output):
        prompt = PromptToolkitInput()
    app = prompt._session.app
    monkeypatch.setattr(prompt._session.default_buffer, "load_history_if_not_yet_loaded", lambda: None)
    prompt._session.default_buffer._working_lines[prompt._session.default_buffer.working_index] = draft
    prompt._session.default_buffer.cursor_position = len(draft)
    prompt.set_status_lines(tuple(_status(f"agent {i}") for i in range(6)))
    prompt.set_stream_lines(("live 1", "live 2", "live 3"))
    prompt.set_pending_messages(tuple(f"queued {i}" for i in range(20)))
    prompt.set_pending_follow_ups(("deferred",))

    try:
        with set_app(app):
            budget = prompt._get_bottom_bar_budget()
            assert budget is not None
            assert prompt._bottom_bar.reserved_layout_rows() <= budget
            app.renderer.render(app, app.layout)
            screen = app.renderer._last_screen
            assert screen is not None
            rendered = ["".join(cells[column].char for column in range(80)) for cells in screen.data_buffer.values()]
        text = "\n".join(rendered)
        assert "Window too small" not in text
        assert "agent 0" in text
        assert "Next step: 20 · Task end: 1" in text
        assert "more" in text
        assert "draft" in text if draft else USER_MESSAGE_MARK in text
    finally:
        prompt._bottom_bar.stop()


@pytest.mark.parametrize("rows", [8, 12, 24])
def test_picker_keeps_choice_visible_with_large_queue(monkeypatch: pytest.MonkeyPatch, rows: int) -> None:
    from prompt_toolkit.application.current import create_app_session, set_app
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.output import DummyOutput

    import klaude_code.tui.input.prompt_toolkit as module

    output = DummyOutput()
    monkeypatch.setattr(output, "get_size", lambda: Size(rows=rows, columns=80))
    monkeypatch.setattr(module, "install_renderer_flush_guard", lambda _: None)
    with create_app_session(input=DummyInput(), output=output):
        prompt = PromptToolkitInput()
    app = prompt._session.app
    monkeypatch.setattr(prompt._session.default_buffer, "load_history_if_not_yet_loaded", lambda: None)
    prompt.set_status_lines(tuple(_status(f"agent {i}") for i in range(6)))
    prompt.set_pending_messages(tuple(f"queued {i}" for i in range(20)))
    picker = prompt._model_picker
    assert picker is not None
    picker.set_content(
        message="Select a model:",
        models=[ModelCatalogEntry(selector="one@p", model_name="model one", provider="p", model_id="one")],
    )
    if picker._search_buffer is not None:
        monkeypatch.setattr(picker._search_buffer, "load_history_if_not_yet_loaded", lambda: None)

    try:
        with set_app(app):
            picker.open()
            app.renderer.render(app, app.layout)
            screen = app.renderer._last_screen
            assert screen is not None
            rendered = "\n".join(
                "".join(cells[column].char for column in range(80)) for cells in screen.data_buffer.values()
            )
        assert "Window too small" not in rendered
        assert "Select a model:" in rendered
        assert "model one" in rendered
        assert "agent 0" in rendered
        assert "Next step: 20" in rendered
    finally:
        picker.close()
        prompt._bottom_bar.stop()


@pytest.mark.parametrize("rows, panel_height", [(8, 0), (9, 1)])
def test_completion_panel_shrinks_before_editor_and_status(
    monkeypatch: pytest.MonkeyPatch, rows: int, panel_height: int
) -> None:
    from prompt_toolkit.application.current import create_app_session, set_app
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import DummyInput
    from prompt_toolkit.output import DummyOutput

    import klaude_code.tui.input.prompt_toolkit as module

    output = DummyOutput()
    monkeypatch.setattr(output, "get_size", lambda: Size(rows=rows, columns=80))
    monkeypatch.setattr(module, "install_renderer_flush_guard", lambda _: None)
    with create_app_session(input=DummyInput(), output=output):
        prompt = PromptToolkitInput()
    app = prompt._session.app
    monkeypatch.setattr(prompt._session.default_buffer, "load_history_if_not_yet_loaded", lambda: None)
    completions = [Completion(text=f"model {i}", display=f"model {i}") for i in range(20)]
    monkeypatch.setattr(prompt, "_get_completion_panel_snapshot", lambda: (completions, 0))
    prompt.set_status_lines((_status("Loading…"),))
    prompt.set_pending_messages(tuple(f"queued {i}" for i in range(20)))

    try:
        with set_app(app):
            assert prompt._get_completion_panel_height() == panel_height
            app.renderer.render(app, app.layout)
            screen = app.renderer._last_screen
            assert screen is not None
            rendered = "\n".join(
                "".join(cells[column].char for column in range(80)) for cells in screen.data_buffer.values()
            )
        assert "Window too small" not in rendered
        assert "Loading…" in rendered
        assert "Next step: 20" in rendered
        assert USER_MESSAGE_MARK in rendered
        assert ("model 0" in rendered) == (panel_height > 0)
    finally:
        prompt._bottom_bar.stop()


def test_prompt_frame_computes_layout_once_and_coalesces_key_invalidations(monkeypatch: pytest.MonkeyPatch) -> None:
    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.input import create_pipe_input

    async def scenario() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            prompt = PromptToolkitInput()
            app = prompt._session.app
            bar = prompt._bottom_bar
            # Measure the underlying calculation, excluding cached reads.
            compute = Mock(wraps=bar._compute_layout)
            monkeypatch.setattr(bar, "_compute_layout", compute)
            rendered = asyncio.Event()
            app.after_render += lambda _: rendered.set()
            task = asyncio.create_task(app.run_async())
            try:
                await asyncio.wait_for(rendered.wait(), 1)
                layout_calls = compute.call_count
                invalidations = Mock(wraps=app.invalidate)
                monkeypatch.setattr(app, "invalidate", invalidations)
                typed = asyncio.Event()
                buffer = prompt._session.default_buffer
                buffer.on_text_changed += lambda _: typed.set() if len(buffer.text) == 100 else None
                pipe.send_text("x" * 100)
                await asyncio.wait_for(typed.wait(), 1)
                await asyncio.sleep(0.03)
                assert invalidations.call_count <= 102
                assert layout_calls == 1
            finally:
                app.exit()
                await task

    asyncio.run(scenario())


def test_static_status_starts_no_spinner() -> None:
    async def scenario() -> None:
        invalidate = Mock()
        bar = PromptBottomBar(invalidate=invalidate)
        try:
            bar.set_status_lines((PromptStatusLine("◈ 1 shells", show_spinner=False),))
            assert bar._status_spinner_task is None
        finally:
            bar.stop()

    asyncio.run(scenario())


def test_completion_height_holds_until_new_results_settle() -> None:
    prompt: Any = _build_input("@f")
    buffer = prompt._session.default_buffer
    initial = Document("@f", 2)
    buffer.complete_state = CompletionState(initial, [Completion(f"file-{index}") for index in range(12)])
    assert prompt._get_completion_panel_height() == 10

    updated = Document("@filter", 7)
    buffer.document = updated
    buffer.complete_state = None
    prompt._pending_completion_document = updated
    assert prompt._get_completion_panel_height() == 10

    buffer.complete_state = CompletionState(updated, [Completion("filtered")])
    assert prompt._get_completion_panel_height() == 10
    prompt._completion_finished(updated, True)
    assert prompt._get_completion_panel_height() == 1


def test_narrow_metadata_keeps_same_footer_height_after_turn() -> None:
    from prompt_toolkit.application import Application

    from klaude_code.tui.machine import _StatusMetadataText

    prompt = _build_input("")
    output = DummyOutput()
    output.get_size = lambda: Size(rows=24, columns=33)  # ty: ignore[invalid-assignment]
    app: Application[None] = Application(input=DummyInput(), output=output)
    renderer = TUICommandRenderer(
        theme="dark", status_sink=lambda lines, separator: prompt.set_status_lines(lines, separator_text=separator)
    )
    renderer.console.width = 33
    renderer.set_prompt_status_active(True)
    renderer.spinner_start()
    renderer.spinner_update(
        metadata_text=_StatusMetadataText(
            lambda: Text("in 252.3k · cache 246.1k (97%) · out 4.3k"),
            lambda: Text("252.3k 246.1k 4.3k"),
        ),
        status_lines=(SpinnerStatusLine(text="Working"),),
    )

    with set_app(app):
        running_height = prompt._get_input_footer_height()
        running_metadata = prompt._bottom_bar.metadata_footer_lines
        renderer.spinner_stop()
        assert prompt._get_input_footer_height() == running_height == 2
        assert prompt._bottom_bar.metadata_footer_lines == running_metadata == ("252.3k 246.1k 4.3k",)


def test_pause_for_external_input_preserves_late_edits_and_releases_on_cancel() -> None:
    from prompt_toolkit.buffer import Buffer

    async def _run() -> None:
        prompt = _build_input("draft")
        prompt._session.default_buffer = Buffer(document=Document("draft", cursor_position=5))
        prompt._prompt_active = True
        loop = asyncio.get_running_loop()
        in_flight: asyncio.Future[None] = loop.create_future()
        prompt._session.app._running_in_terminal_f = in_flight  # pyright: ignore[reportPrivateUsage]

        exited = False

        def fake_exit(*, exception: BaseException | None = None) -> None:
            nonlocal exited
            del exception
            exited = True
            prompt._prompt_active = False
            waiter = prompt._prompt_pause_waiter
            prompt._prompt_pause_waiter = None
            if waiter is not None and not waiter.done():
                waiter.set_result(None)

        prompt._session.app.exit = fake_exit  # ty: ignore[invalid-assignment]

        pause_task = asyncio.create_task(prompt.pause_for_external_input())
        await asyncio.sleep(0)
        # User continues typing while the previous terminal frame finishes.
        prompt._session.default_buffer.insert_text(" more")
        in_flight.set_result(None)
        resume = await pause_task
        assert exited
        assert prompt._resumed_buffer_text == "draft more"
        assert prompt._resumed_cursor_position == 10
        resume()
        assert prompt._external_input_pause_count == 0
        assert prompt._external_input_resume_event.is_set()

        # Cancelling while awaiting an in-flight write releases pause state cleanly.
        prompt._prompt_active = True
        in_flight_2: asyncio.Future[None] = loop.create_future()
        prompt._session.app._running_in_terminal_f = in_flight_2  # pyright: ignore[reportPrivateUsage]
        cancel_task = asyncio.create_task(prompt.pause_for_external_input())
        await asyncio.sleep(0)
        cancel_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancel_task
        assert prompt._external_input_pause_count == 0
        assert prompt._external_input_resume_event.is_set()
        assert prompt._prompt_pause_waiter is None

    asyncio.run(_run())


def test_concurrent_pause_second_caller_waits_when_first_cancels() -> None:
    from prompt_toolkit.buffer import Buffer

    async def _run() -> None:
        prompt = _build_input("draft")
        prompt._session.default_buffer = Buffer(document=Document("draft", cursor_position=5))
        prompt._prompt_active = True
        loop = asyncio.get_running_loop()
        in_flight: asyncio.Future[None] = loop.create_future()
        prompt._session.app._running_in_terminal_f = in_flight  # pyright: ignore[reportPrivateUsage]

        exited = False

        def fake_exit(*, exception: BaseException | None = None) -> None:
            nonlocal exited
            del exception
            exited = True
            prompt._prompt_active = False
            waiter = prompt._prompt_pause_waiter
            prompt._prompt_pause_waiter = None
            if waiter is not None and not waiter.done():
                waiter.set_result(None)

        prompt._session.app.exit = fake_exit  # ty: ignore[invalid-assignment]

        first = asyncio.create_task(prompt.pause_for_external_input())
        await asyncio.sleep(0)
        second = asyncio.create_task(prompt.pause_for_external_input())
        await asyncio.sleep(0)

        # Cancel the first caller while write is still in flight: second must NOT acquire stdin early.
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        await asyncio.sleep(0)
        assert not second.done()
        assert not exited
        assert prompt._external_input_pause_count == 1

        # Once the write finishes, the second caller takes over, pauses the prompt, and resolves.
        in_flight.set_result(None)
        resume = await second
        assert exited
        assert not prompt._prompt_active
        resume()
        assert prompt._external_input_pause_count == 0
        assert prompt._external_input_resume_event.is_set()

    asyncio.run(_run())


def test_prompt_loop_defers_prompt_if_paused_during_output_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _run() -> None:
        prompt = _build_input("")
        prompt._pre_prompt = None
        prompt._on_prompt_start = None
        prompt._on_prompt_end = None
        prompt._exit_requested = False
        prompt._session.app.output = DummyOutput()

        loop = asyncio.get_running_loop()
        output_gate: asyncio.Future[None] = loop.create_future()
        wait_entered = asyncio.Event()
        prompt_started = asyncio.Event()

        async def fake_wait_for_output(_output: object) -> None:
            wait_entered.set()
            await output_gate

        async def fake_prompt_async(**_kwargs: object) -> str:
            prompt_started.set()
            prompt._exit_requested = True
            return ""

        monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.wait_for_terminal_output", fake_wait_for_output)
        prompt._session.prompt_async = fake_prompt_async  # ty: ignore[invalid-assignment]

        loop_task = asyncio.create_task(prompt._run_prompt_loop())
        await wait_entered.wait()

        # Pause starts and returns immediately while REPL is awaiting terminal output.
        resume = await prompt.pause_for_external_input()
        assert prompt._external_input_pause_count == 1

        # Releasing terminal output must NOT start prompt_async while still paused.
        output_gate.set_result(None)
        await asyncio.sleep(0.02)
        assert not prompt_started.is_set()
        assert not prompt._prompt_active

        # Resuming lets prompt_async start and exit cleanly.
        resume()
        await asyncio.wait_for(loop_task, timeout=1.0)
        assert prompt_started.is_set()

    asyncio.run(_run())
