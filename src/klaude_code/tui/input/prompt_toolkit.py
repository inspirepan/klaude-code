from __future__ import annotations

import asyncio
import contextlib
import os
import re
import shlex
import shutil
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any, NamedTuple, override

from prompt_toolkit import PromptSession
from prompt_toolkit.application.current import get_app, set_app
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import CompleteEvent, Completer, Completion, ThreadedCompleter
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText, StyleAndTextTuples, to_plain_text
from prompt_toolkit.formatted_text.utils import fragment_list_to_text, fragment_list_width
from prompt_toolkit.history import FileHistory
from prompt_toolkit.input.vt100 import Vt100Input
from prompt_toolkit.key_binding import merge_key_bindings
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.layout.containers import ConditionalContainer, Container, HSplit, VerticalAlign, Window
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.processors import Processor, Transformation, TransformationInput
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.styles import DynamicStyle
from prompt_toolkit.utils import get_cwidth
from rich.text import Text

from klaude_code.app.ports import InputProviderABC
from klaude_code.config import load_config
from klaude_code.const import STATUS_HINT_TEXT, project_key_from_path
from klaude_code.protocol.message import UserInputPayload
from klaude_code.protocol.model_catalog import ModelCatalog
from klaude_code.tui.command.registry import has_standalone_command, is_exit_input, requires_client_dispatch
from klaude_code.tui.command.types import CommandInfo
from klaude_code.tui.commands import PromptStatusLine
from klaude_code.tui.components.common import format_model_with_effort
from klaude_code.tui.components.user_input import USER_MESSAGE_MARK
from klaude_code.tui.input.color_scheme import (
    COLOR_SCHEME_REPORT_DISABLE,
    COLOR_SCHEME_REPORT_ENABLE,
    install_color_scheme_sequences,
)
from klaude_code.tui.input.completers import (
    AT_TOKEN_PATTERN,
    SKILL_TOKEN_PATTERN,
    cached_completion_matches,
    create_repl_completer,
)
from klaude_code.tui.input.completion_menu import (
    build_completion_panel_fragments,
    customize_completion_menus,
    remove_completion_menu_floats,
)
from klaude_code.tui.input.csi_u import KITTY_KEYBOARD_RESET, install_csi_u_sequences
from klaude_code.tui.input.draft_store import SessionDraftStore
from klaude_code.tui.input.drag_drop import convert_dropped_text
from klaude_code.tui.input.flicker_safe_stdout import (
    flicker_safe_patch_stdout,
    install_application_frames,
    install_renderer_flush_guard,
    suspend_flicker_safe_stdout,
    wait_for_terminal_output,
)
from klaude_code.tui.input.images import (
    capture_clipboard_tag,
    extract_images_from_text,
)
from klaude_code.tui.input.input_highlighter import InputHighlightProcessor, fold_input_markers
from klaude_code.tui.input.key_bindings import completion_submits_on_enter, create_key_bindings
from klaude_code.tui.input.paste import (
    expand_paste_markers,
    expand_paste_markers_for_history,
)
from klaude_code.tui.input.program_status import ProgramStatusParser
from klaude_code.tui.input.prompt_status_bar import PromptBottomBar, _truncate_line
from klaude_code.tui.input.pt_theme import (
    CLASS_LINES,
    CLASS_META,
    CLASS_METADATA_FOOTER,
    CLASS_PROMPT_CONTEXT,
    CLASS_TOOL_RESULT,
    get_base_style,
)
from klaude_code.tui.input.resize_watcher import ResizeWatcher
from klaude_code.tui.input.shortcut_overlay import ShortcutHelpOverlay
from klaude_code.tui.layout import L0_CONTENT_INDENT, L0_CONTENT_PAD
from klaude_code.tui.task_browser import TaskBrowser
from klaude_code.tui.terminal.model_selector import ModelSelectionResult, ModelSelectOverlay
from klaude_code.tui.terminal.program_status import ProgramStatusReporter
from klaude_code.tui.terminal.selector import ItemStyleTransform, SelectItem, SelectOverlay
from klaude_code.tui.transcript_detail import TranscriptDetail
from klaude_code.tui.workspace import active_work_dir

# Style class tokens used by the REPL prompt. The concrete colors live in
# ``pt_theme.py`` so that hex values follow the resolved light/dark palette.
INPUT_PROMPT_STYLE = "class:prompt"
INPUT_PROMPT_RUNNING_STYLE = "class:prompt.running"
INPUT_PROMPT_BASH_STYLE = "class:prompt.bash"
INPUT_RULE_BTW_STYLE = "class:input.rule.btw"
_INPUT_HEIGHT_SAFETY_ROWS = 1
_DRAFT_SAVE_DELAY_S = 0.5
_REWIND_CONFIRM_DELAY_S = 0.8

_REMOTE_URL_RE = re.compile(r"(?:.*[:/])([^/]+)/([^/]+?)(?:\.git)?$")

# The prompt footer is re-rendered on every frame (spinner runs at ~8fps while
# an agent streams). Reading .git/HEAD and .git/config from disk each frame is
# wasted event-loop time; branch switches are rare, so cache with a short TTL.
_GIT_INFO_CACHE_TTL_S = 5.0
_git_info_cache: tuple[float, Path, tuple[str | None, str | None]] | None = None


def _side_question_hint(text: str) -> str | None:
    parts = text.split(maxsplit=1)
    if parts and parts[0].lower() == "/btw":
        return "enter to ask" if len(parts) == 2 and parts[1].strip() else ""
    return None


class _PromptPaused(Exception):
    """Internal signal used to pause the REPL while another prompt_toolkit app owns stdin."""


class _SubmittedInput(NamedTuple):
    payload: UserInputPayload
    session_id: str | None


class _UserCtrlDExit(EOFError):
    """Ctrl-D on an empty editor."""


class _TrackedThreadedCompleter(ThreadedCompleter):
    def __init__(
        self,
        completer: Completer,
        on_empty: Callable[[Document], None],
        on_done: Callable[[Document, bool], None] | None = None,
    ) -> None:
        super().__init__(completer)
        self._on_empty = on_empty
        self._on_done = on_done

    @override
    async def get_completions_async(
        self, document: Document, complete_event: CompleteEvent
    ) -> AsyncGenerator[Completion]:
        completed = False
        try:
            found = False
            async with contextlib.aclosing(super().get_completions_async(document, complete_event)) as completions:
                async for completion in completions:
                    found = True
                    yield completion
            if not found:
                self._on_empty(document)
            completed = True
        finally:
            if self._on_done is not None:
                # Let Buffer release its single-completer guard before retrying.
                asyncio.get_running_loop().call_soon(self._on_done, document, completed)


class _BtwPlaceholderProcessor(Processor):
    """Show ghost text after the `/btw ` mode prefix."""

    @override
    def apply_transformation(self, transformation_input: TransformationInput) -> Transformation:
        placeholder = ""
        if (
            transformation_input.lineno == 0
            and transformation_input.document.text == "/btw "
            and transformation_input.document.is_cursor_at_the_end
        ):
            placeholder = "Ask a side question"
        return Transformation(fragments=[*transformation_input.fragments, ("class:placeholder", placeholder)])


def _get_git_info_cached() -> tuple[str | None, str | None]:
    """TTL-cached wrapper around :func:`_get_git_info`, keyed by the workspace dir."""
    global _git_info_cache
    now = time.monotonic()
    base = active_work_dir()
    if _git_info_cache is not None:
        cached_at, cached_base, cached_info = _git_info_cache
        if cached_base == base and now - cached_at < _GIT_INFO_CACHE_TTL_S:
            return cached_info
    info = _get_git_info(base)
    _git_info_cache = (now, base, info)
    return info


def _get_git_info(base: Path) -> tuple[str | None, str | None]:
    """Return (repo_display, branch) by reading .git directly, no subprocess.

    repo_display is "org/repo" parsed from the origin remote URL, or None.
    branch is the current branch name, or None for detached HEAD / non-git.
    """
    for directory in [base, *base.parents]:
        git_path = directory / ".git"
        if not git_path.exists():
            continue
        try:
            if git_path.is_file():
                text = git_path.read_text().strip()
                if text.startswith("gitdir: "):
                    resolved = text[8:]
                    git_path = Path(resolved) if Path(resolved).is_absolute() else (directory / resolved).resolve()

            # Branch from HEAD
            branch: str | None = None
            head = (git_path / "HEAD").read_text().strip()
            if head.startswith("ref: refs/heads/"):
                branch = head[16:]

            # Repo name from origin remote URL in config
            repo_display: str | None = None
            config_file = git_path / "config"
            if config_file.is_file():
                in_origin = False
                for line in config_file.read_text().splitlines():
                    stripped = line.strip()
                    if stripped == '[remote "origin"]':
                        in_origin = True
                    elif stripped.startswith("["):
                        in_origin = False
                    elif in_origin and stripped.startswith("url = "):
                        m = _REMOTE_URL_RE.match(stripped[6:].strip())
                        if m:
                            repo_display = f"{m.group(1)}/{m.group(2)}"
                        break

            return repo_display, branch
        except Exception:
            pass
        return None, None
    return None, None


# ---------------------------------------------------------------------------
# Layout helpers
# ---------------------------------------------------------------------------


def _find_window_for_buffer(container: Container, target_buffer: Buffer) -> Window | None:
    if isinstance(container, Window):
        content = container.content
        if isinstance(content, BufferControl) and content.buffer is target_buffer:
            return container

    for child in container.get_children():
        found = _find_window_for_buffer(child, target_buffer)
        if found is not None:
            return found
    return None


# ---------------------------------------------------------------------------
# History helpers
# ---------------------------------------------------------------------------


class _PasteAwareFileHistory(FileHistory):
    """Store expanded paste content so recalled history entries stay reusable."""

    @override
    def append_string(self, string: str) -> None:
        super().append_string(expand_paste_markers_for_history(string))

    def newest_entries(self) -> list[str]:
        entries = reversed(self.get_strings()) if self._loaded else self.load_history_strings()
        return list(dict.fromkeys(entry for entry in entries if entry.strip()))


def _history_matches(text: str, token: str) -> bool:
    characters = iter(text.casefold())
    return all(character in characters for character in token.casefold())


def _editor_command() -> list[str]:
    for name in ("VISUAL", "EDITOR"):
        if command := shlex.split(os.getenv(name, "")):
            return command
    for executable in ("nvim", "vim", "vi", "nano"):
        if path := shutil.which(executable):
            return [path]
    return []


# ---------------------------------------------------------------------------
# PromptToolkitInput
# ---------------------------------------------------------------------------


class PromptToolkitInput(InputProviderABC):
    def __init__(
        self,
        prompt: str = USER_MESSAGE_MARK,
        pre_prompt: Callable[[], None] | None = None,
        post_prompt: Callable[[], None] | None = None,
        on_prompt_start: Callable[[], None] | None = None,
        on_prompt_end: Callable[[], None] | None = None,
        on_user_activity: Callable[[], None] | None = None,
        on_change_model: Callable[[ModelSelectionResult], Awaitable[None]] | None = None,
        on_cycle_effort: Callable[[], Awaitable[None]] | None = None,
        get_current_model_config_name: Callable[[], str | None] | None = None,
        get_active_model_name: Callable[[], str | None] | None = None,
        get_current_model_provider_name: Callable[[], str | None] | None = None,
        get_current_model_effort: Callable[[], str | None] | None = None,
        get_current_model_speed: Callable[[], str | None] | None = None,
        command_info_provider: Callable[[], list[CommandInfo]] | None = None,
        dequeue_pending_messages: Callable[[], Awaitable[tuple[str, ...]]] | None = None,
        request_interrupt: Callable[[], None] | None = None,
        refresh_status: Callable[[], None] | None = None,
        request_toggle_transcript: Callable[[], None] | None = None,
        request_toggle_diffs: Callable[[], None] | None = None,
        request_refresh_transcript: Callable[[], None] | None = None,
        on_color_scheme_change: Callable[[str], None] | None = None,
        get_model_catalog: Callable[[], Awaitable[ModelCatalog | None]] | None = None,
        program_status: ProgramStatusReporter | None = None,
        exit_as_input: bool = False,
        draft_store: SessionDraftStore | None = None,
        get_model_label: Callable[[], str | None] | None = None,
        get_provider_label: Callable[[], str | None] | None = None,
        transcript_detail: TranscriptDetail | None = None,
    ):
        self._exit_as_input = exit_as_input
        self._prompt_text = prompt
        self._pre_prompt = pre_prompt
        self._post_prompt = post_prompt
        self._on_prompt_start = on_prompt_start
        self._on_prompt_end = on_prompt_end
        self._on_user_activity = on_user_activity
        self._on_change_model = on_change_model
        self._on_cycle_effort = on_cycle_effort
        self._get_model_catalog = get_model_catalog
        self._model_catalog_task: asyncio.Task[None] | None = None
        self._get_current_model_config_name = get_current_model_config_name
        self._get_active_model_name = get_active_model_name
        self._get_current_model_provider_name = get_current_model_provider_name
        self._get_current_model_effort = get_current_model_effort
        self._get_current_model_speed = get_current_model_speed
        self._get_model_label = get_model_label
        self._get_provider_label = get_provider_label
        self._command_info_provider = command_info_provider
        self._dequeue_pending_messages = dequeue_pending_messages
        self._request_interrupt = request_interrupt
        self._refresh_status = refresh_status
        self._request_toggle_transcript = request_toggle_transcript
        self._request_toggle_diffs = request_toggle_diffs
        self._request_refresh_transcript = request_refresh_transcript
        self._on_color_scheme_change = on_color_scheme_change
        self._resize_watcher: ResizeWatcher | None = None
        self._next_prefill_text: str | None = None
        self._resumed_buffer_text: str | None = None
        self._resumed_cursor_position: int | None = None
        self._editor_undo_document: Document | None = None
        self._external_editor_task: asyncio.Task[None] | None = None
        self._session_id: str | None = None
        self._draft_store = draft_store
        self._transcript_detail = transcript_detail
        self._draft_timer: asyncio.TimerHandle | None = None
        self._prompt_suggestion: str | None = None
        self._toast: tuple[str, str] | None = None
        self._toast_timer: asyncio.TimerHandle | None = None
        self._toast_deadline: float | None = None
        self._idle_exit_deadline: float | None = None
        self._idle_rewind_deadline: float | None = None
        self._idle_shortcut_just_armed = False
        self._last_completion_panel_completions: tuple[Completion, ...] = ()
        self._last_completion_panel_selected_index: int | None = None
        self._completion_panel_rows = 0
        self._last_completion_panel_context_key: str | None = None
        self._empty_completion_document: Document | None = None
        self._pending_completion_document: Document | None = None
        self._completion_task: asyncio.Task[None] | None = None
        self._completion_panel_snapshot_cache: (
            tuple[tuple[int, int, int | None, str], tuple[list[Completion], int | None]] | None
        ) = None
        self._queued_edit_active = False
        self._follow_up_submission = False
        self._prompt_result_follow_up = False
        self._agent_running = False
        self._prompt_active = False
        self._exit_requested = False
        self._ended_by_tty_eof = False
        self._prompt_pause_waiter: asyncio.Future[None] | None = None
        self._external_input_pause_count = 0
        self._external_input_resume_event = asyncio.Event()
        self._external_input_resume_event.set()
        self._submitted_inputs: asyncio.Queue[_SubmittedInput | BaseException | None] = asyncio.Queue()

        self._bottom_bar = PromptBottomBar(
            invalidate=self._invalidate_app,
            has_draft=lambda: bool(self._session.default_buffer.text),
            refresh_status=refresh_status,
            available_rows=self._get_bottom_bar_budget,
        )

        # Teach the vt100 parser kitty CSI-u key encodings before any input is
        # parsed, so a leaked kitty keyboard mode cannot turn Ctrl+<key> into a
        # task-interrupting Escape plus garbage text.
        install_csi_u_sequences()
        # Same defense for mode-2031 color-scheme reports, which additionally
        # feed the theme-switch callback when one is configured.
        install_color_scheme_sequences()

        self._session = self._build_prompt_session(prompt)
        self._session.default_buffer.accept_handler = self._accept_input
        terminal_input = self._session.app.input
        if program_status is not None and isinstance(terminal_input, Vt100Input):
            terminal_input.vt100_parser = ProgramStatusParser(
                terminal_input.vt100_parser, program_status.receive_capabilities
            )
            self._session.app.before_render += lambda _: program_status.start_detection()
        self._session.app.key_processor.before_key_press += self._handle_user_activity
        self._session.app.key_processor.after_key_press += self._cancel_idle_shortcut_after_other_key
        self._setup_overlays()
        self._apply_layout_customizations()
        app = self._session.app
        if self._request_refresh_transcript is not None:
            self._resize_watcher = ResizeWatcher(
                self._request_refresh_transcript, initial_width=app.output.get_size().columns
            )
        self._defer_prompt_erase = install_application_frames(
            app, on_resize=self._resize_watcher.notify_resize if self._resize_watcher is not None else None
        )

    def _handle_user_activity(self, _sender: object) -> None:
        if self._on_user_activity is not None:
            self._on_user_activity()

    def show_toast(self, message: str, *, duration_s: float = 2.0, style: str = CLASS_META) -> None:
        if self._toast_timer is not None:
            self._toast_timer.cancel()
            self._toast_timer = None
        self._idle_exit_deadline = None
        self._idle_rewind_deadline = None
        self._toast = (style, " ".join(message.splitlines()))
        self._toast_deadline = time.monotonic() + duration_s
        with contextlib.suppress(RuntimeError):
            self._toast_timer = asyncio.get_running_loop().call_later(duration_s, self.clear_toast)
        self._invalidate_app()

    def clear_toast(self) -> None:
        if self._toast_timer is not None:
            self._toast_timer.cancel()
            self._toast_timer = None
        self._toast_deadline = None
        self._idle_exit_deadline = None
        self._idle_rewind_deadline = None
        if self._toast is not None:
            self._toast = None
            self._invalidate_app()

    def _confirm_idle_exit(self, event: KeyPressEvent) -> None:
        now = time.monotonic()
        if self._idle_exit_deadline is not None and now < self._idle_exit_deadline:
            self.clear_toast()
            event.app.exit(exception=KeyboardInterrupt(), style="class:aborting")
        else:
            duration_s = 2.0
            self.show_toast("ctrl-c again to exit", duration_s=duration_s)
            self._idle_exit_deadline = now + duration_s
            self._idle_shortcut_just_armed = True

    def _confirm_idle_rewind(self, immediate: bool = False) -> None:
        now = time.monotonic()
        if immediate or (self._idle_rewind_deadline is not None and now < self._idle_rewind_deadline):
            self.clear_toast()
            self._submitted_inputs.put_nowait(_SubmittedInput(UserInputPayload(text="/rewind"), self._session_id))
        else:
            self.show_toast("esc again to rewind", duration_s=_REWIND_CONFIRM_DELAY_S)
            self._idle_rewind_deadline = now + _REWIND_CONFIRM_DELAY_S
            self._idle_shortcut_just_armed = True

    def _cancel_idle_shortcut_after_other_key(self, _sender: object) -> None:
        if self._idle_shortcut_just_armed:
            self._idle_shortcut_just_armed = False
        elif self._idle_exit_deadline is not None or self._idle_rewind_deadline is not None:
            self.clear_toast()

    @property
    def ended_by_tty_eof(self) -> bool:
        return self._ended_by_tty_eof

    def request_exit(self) -> None:
        """End the input loop from the host.

        The active prompt is aborted like a pause; ``_iter_inputs_inner``
        sees the flag and returns, which ends the runner's input loop and
        triggers normal Runtime cleanup.
        """
        self._exit_requested = True
        self._flush_draft()
        self._close_overlays()
        self._external_input_resume_event.set()
        self._cancel_model_catalog_request()
        if self._prompt_active:
            with contextlib.suppress(Exception):
                self._session.app.exit(exception=_PromptPaused())

    def has_input_text(self) -> bool:
        """Whether the input box currently holds text.

        Esc reads this before asking for a retraction: a prefill has nowhere
        to land while the buffer is occupied (see ``set_next_prefill``), so
        retracting would drop the interrupted message with no way back.
        Between prompts the text lives in the stashed resume/prefill slots,
        which count the same way.
        """
        if self._prompt_active:
            with contextlib.suppress(Exception):
                return bool(self._session.default_buffer.text)
        return bool(self._resumed_buffer_text if self._resumed_buffer_text is not None else self._next_prefill_text)

    def _preserve_stale_session_inputs(self, old_session_id: str) -> None:
        """Drain queued submissions belonging to the outgoing session and preserve them as its draft."""
        kept: list[_SubmittedInput | BaseException | None] = []
        stale_texts: list[str] = []
        while True:
            try:
                item = self._submitted_inputs.get_nowait()
            except asyncio.QueueEmpty:
                break
            if isinstance(item, _SubmittedInput) and item.session_id == old_session_id:
                if item.payload.text.strip():
                    stale_texts.append(item.payload.text)
            else:
                kept.append(item)
        for item in kept:
            self._submitted_inputs.put_nowait(item)
        if stale_texts and self._draft_store is not None:
            existing = self._draft_store.load(old_session_id)
            parts = [*stale_texts, *([existing] if existing else [])]
            self._draft_store.save(old_session_id, "\n\n".join(parts))

    def set_active_session(self, session_id: str) -> None:
        if session_id == self._session_id:
            return
        if self._draft_store is None:
            self._draft_store = SessionDraftStore()
        if self._session_id is not None:
            old_session_id = self._session_id
            self._flush_draft()
            self._preserve_stale_session_inputs(old_session_id)
            self._close_overlays()
            self._next_prefill_text = None
            self._resumed_buffer_text = None
            self._resumed_cursor_position = None
            self._editor_undo_document = None
            self._queued_edit_active = False
        self._session_id = session_id
        if self._resumed_buffer_text is not None or self._next_prefill_text is not None:
            return
        if self._prompt_active:
            self._session.default_buffer.reset(Document(self._draft_store.load(session_id) or ""))
            self._dismiss_completion()
            self._invalidate_app()

    def _cancel_draft_timer(self) -> None:
        if self._draft_timer is not None:
            self._draft_timer.cancel()
            self._draft_timer = None

    def _schedule_draft_save(self, _buffer: Buffer) -> None:
        if self._session_id is not None:
            self._cancel_draft_timer()
            with contextlib.suppress(RuntimeError):
                self._draft_timer = asyncio.get_running_loop().call_later(_DRAFT_SAVE_DELAY_S, self._flush_draft)

    def _flush_draft(self) -> None:
        self._cancel_draft_timer()
        if self._session_id is None or self._draft_store is None:
            return
        text = self._session.default_buffer.text if self._prompt_active else self._resumed_buffer_text
        if text is not None:
            self._draft_store.save(self._session_id, text)

    def set_next_prefill(self, text: str | None) -> None:
        self._next_prefill_text = text
        if not text or not self._prompt_active or self._is_agent_running():
            return
        with contextlib.suppress(Exception):
            if self._session.default_buffer.text:
                # The user started typing after the prefill was armed.
                # Overwriting that would be worse than dropping the prefill,
                # and holding the prefill back would resurface the interrupted
                # text on some later prompt.
                self._next_prefill_text = None
                return
        with contextlib.suppress(Exception):
            self._session.default_buffer.document = Document(text, cursor_position=len(text))
            self._next_prefill_text = None
            self._invalidate_app()

    def set_stream_lines(
        self,
        lines: tuple[str, ...],
        *,
        end_of_stream: bool = False,
        style_class: str = CLASS_TOOL_RESULT,
    ) -> None:
        self._bottom_bar.set_stream_lines(
            lines,
            end_of_stream=end_of_stream,
            style_class=style_class,
        )

    def set_status_lines(
        self,
        lines: tuple[PromptStatusLine, ...],
        *,
        separator_text: str | None = None,
    ) -> None:
        self._bottom_bar.set_status_lines(
            lines,
            separator_text=separator_text,
        )

    def set_pending_messages(self, messages: tuple[str, ...]) -> None:
        self._bottom_bar.set_pending_messages(messages)

    def set_pending_follow_ups(self, messages: tuple[str, ...]) -> None:
        self._bottom_bar.set_pending_follow_ups(messages)

    def _set_follow_up_submission(self, follow_up: bool) -> None:
        self._follow_up_submission = follow_up

    def set_agent_running(self, running: bool) -> None:
        if self._agent_running == running:
            return
        self._agent_running = running
        if running and self._idle_rewind_deadline is not None:
            self.clear_toast()
        self._bottom_bar.set_agent_running(running)

    def set_startup_loading(self, loading: bool) -> None:
        self._bottom_bar.set_startup_loading(loading)

    def set_startup_loading_title(self, title: str | None) -> None:
        self._bottom_bar.set_startup_loading_title(title)

    def refresh_model_footer(self) -> None:
        self._invalidate_app()

    def _invalidate_app(self) -> None:
        with contextlib.suppress(Exception):
            self._session.app.invalidate()

    def set_dequeue_pending_messages(
        self, dequeue_pending_messages: Callable[[], Awaitable[tuple[str, ...]]] | None
    ) -> None:
        self._dequeue_pending_messages = dequeue_pending_messages

    async def _dequeue_pending_messages_confirmed(self) -> tuple[str, ...]:
        if self._dequeue_pending_messages is None:
            return ()
        return await self._dequeue_pending_messages()

    def set_interrupt_handler(self, request_interrupt: Callable[[], None] | None) -> None:
        if request_interrupt is self._request_interrupt:
            return
        self._request_interrupt = request_interrupt
        if request_interrupt is not None and (
            self._idle_exit_deadline is not None or self._idle_rewind_deadline is not None
        ):
            self.clear_toast()
        self._invalidate_app()

    async def pause_for_external_input(self) -> Callable[[], None]:
        """Pause the active REPL prompt so a modal selector can read stdin exclusively."""

        editor = self._external_editor_task
        if editor is not None and editor is not asyncio.current_task():
            await asyncio.shield(editor)
        self._external_input_pause_count += 1
        self._cancel_model_catalog_request()
        self._close_overlays()
        self._external_input_resume_event.clear()

        resumed = False

        def _resume() -> None:
            nonlocal resumed
            if resumed:
                return
            resumed = True
            self._external_input_pause_count = max(0, self._external_input_pause_count - 1)
            if self._external_input_pause_count == 0:
                self._external_input_resume_event.set()

        while self._prompt_active:
            existing = self._prompt_pause_waiter
            if existing is not None:
                try:
                    await asyncio.shield(existing)
                except BaseException:
                    _resume()
                    raise
                continue

            loop = asyncio.get_running_loop()
            waiter: asyncio.Future[None] = loop.create_future()
            self._prompt_pause_waiter = waiter
            app = self._session.app
            try:
                while (write := app._running_in_terminal_f) is not None and not write.done():
                    await asyncio.shield(write)
                if not self._prompt_active:
                    self._prompt_pause_waiter = None
                    if not waiter.done():
                        waiter.set_result(None)
                    break
                # Snapshot the latest draft after in-flight writes finish so edits
                # typed during the handoff wait are not lost.
                with contextlib.suppress(Exception):
                    text = self._session.default_buffer.text
                    self._resumed_buffer_text = text or None
                    self._resumed_cursor_position = self._session.default_buffer.cursor_position
                self._flush_draft()
                self._defer_prompt_erase()
                app.exit(exception=_PromptPaused())
            except BaseException as exc:
                self._prompt_pause_waiter = None
                if not waiter.done():
                    waiter.set_result(None)
                if isinstance(exc, asyncio.CancelledError):
                    _resume()
                    raise
                break
            try:
                await asyncio.shield(waiter)
            except BaseException:
                _resume()
                raise
            break
        return _resume

    @override
    def set_prompt_suggestion(self, text: str | None) -> None:
        """Update the predicted-next-prompt state and repaint the placeholder.

        When ``text`` is set and the buffer is empty, the placeholder shows the
        suggestion and pressing Enter or Tab fills the buffer for editing
        (see ``key_bindings.py``). Clearing the buffer shows the suggestion again.
        """
        normalized = text.strip() if isinstance(text, str) else None
        suggestion = normalized or None
        if suggestion == self._prompt_suggestion:
            return
        self._prompt_suggestion = suggestion
        if not self._is_agent_running() and not self._session.default_buffer.text and not self._is_picker_open():
            self._invalidate_app()

    def _get_prompt_suggestion(self) -> str | None:
        return self._prompt_suggestion

    def _build_prompt_session(self, prompt: str) -> PromptSession[str]:
        """Build the prompt_toolkit PromptSession with key bindings and styles."""
        project = project_key_from_path(active_work_dir())
        history_path = Path.home() / ".klaude" / "projects" / project / "input" / "input_history.txt"
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.touch(exist_ok=True)

        self._model_picker: ModelSelectOverlay | None = None
        self._task_picker: TaskBrowser | None = None
        self._history_picker: SelectOverlay[str] | None = None
        self._inline_picker: SelectOverlay[Any] | None = None
        self._shortcut_overlay: ShortcutHelpOverlay | None = None
        self._inline_choice: asyncio.Future[Any] | None = None
        self._task_choice: asyncio.Future[str | None] | None = None
        input_enabled = Condition(lambda: not self._is_picker_open())

        kb = create_key_bindings(
            capture_clipboard_tag=capture_clipboard_tag,
            input_enabled=input_enabled,
            open_model_picker=self._open_model_picker,
            cycle_effort=self._request_cycle_effort if self._on_cycle_effort is not None else None,
            open_external_editor=self._request_external_editor,
            open_history_picker=self._open_history_picker,
            open_shortcut_help=self._open_shortcut_help,
            get_prompt_suggestion=self._get_prompt_suggestion,
            dequeue_pending_messages=self._dequeue_pending_messages_confirmed,
            mark_dequeued_messages_for_edit=self._mark_queued_edit_active,
            has_pending_messages=lambda: self._bottom_bar.has_pending_messages,
            set_follow_up_submission=self._set_follow_up_submission,
            is_agent_running=self._is_agent_running,
            request_interrupt=lambda: self._request_interrupt() if self._request_interrupt is not None else None,
            is_interrupt_available=lambda: self._request_interrupt is not None,
            request_toggle_transcript=self._request_toggle_transcript,
            request_toggle_diffs=self._request_toggle_diffs,
            on_color_scheme_change=self._handle_color_scheme_change if self._on_color_scheme_change else None,
            show_toast=self.show_toast,
            confirm_idle_exit=self._confirm_idle_exit,
            confirm_idle_rewind=self._confirm_idle_rewind,
            completion_panel_visible=self._is_completion_panel_visible,
        )

        @kb.add("escape", filter=input_enabled & Condition(self._is_completion_active))
        def _(_event: object) -> None:
            self._dismiss_completion()

        return PromptSession(
            # Use a stable prompt string; we override the style dynamically in prompt_async.
            [(INPUT_PROMPT_STYLE, prompt)],
            history=_PasteAwareFileHistory(str(history_path)),
            multiline=True,
            cursor=CursorShape.BLINKING_BEAM,
            key_bindings=kb,
            completer=_TrackedThreadedCompleter(
                create_repl_completer(command_info_provider=self._command_info_provider),
                self._remember_empty_completion,
                self._completion_finished,
            ),
            complete_while_typing=False,
            validate_while_typing=False,
            # Avoid reserving extra rows for completion menus in non-fullscreen mode.
            reserve_space_for_menu=0,
            erase_when_done=True,
            eof_exception=_UserCtrlDExit,
            mouse_support=False,
            prompt_continuation=L0_CONTENT_PAD,
            placeholder=self._build_placeholder,
            rprompt=self._get_rprompt_message,
            # Force 24-bit color so hex styles render exactly as specified
            # instead of being snapped to the xterm-256 palette.
            color_depth=ColorDepth.TRUE_COLOR,
            # Pull the shared theme so hex colors here match the rich UI.
            # DynamicStyle re-queries per render, so a runtime theme switch
            # (mode-2031 report) restyles the prompt without a rebuild.
            style=DynamicStyle(get_base_style),
        )

    def _dismiss_completion(self) -> None:
        self._session.default_buffer.cancel_completion()
        self._pending_completion_document = None
        if self._completion_task is not None:
            self._completion_task.cancel()
            self._completion_task = None
        self._empty_completion_document = None
        self._last_completion_panel_completions = ()
        self._completion_panel_rows = 0
        self._completion_panel_snapshot_cache = None

    def _handle_color_scheme_change(self, theme: str) -> None:
        """Forward a terminal color-scheme report and repaint the bottom UI."""
        callback = self._on_color_scheme_change
        if callback is None:
            return
        with contextlib.suppress(Exception):
            callback(theme)
        self._invalidate_app()

    def _build_placeholder(self) -> FormattedText:
        """Show an idle prompt suggestion with its accept hint."""
        if self._is_agent_running():
            return FormattedText([])

        if self._prompt_suggestion:
            hint = "[enter/tab to edit]"
            suggestion = self._prompt_suggestion
            try:
                cols = get_app().output.get_size().columns
            except Exception:
                cols = 80
            # Available width for placeholder = terminal width - prompt mark width.
            prompt_width = get_cwidth(self._prompt_text)
            used = get_cwidth(suggestion) + get_cwidth(hint)
            padding = max(1, cols - prompt_width - used)
            parts: StyleAndTextTuples = [
                ("class:prompt-suggestion", suggestion),
                ("class:placeholder-hint", " " * padding + hint),
            ]
            return FormattedText(parts)

        return FormattedText([])

    def _build_prompt_context_fragments(
        self,
        *,
        prefix: str = "",
        width: int | None = None,
        running_hint: str | None = None,
        hints: tuple[StyleAndTextTuples, ...] = (),
        priority_hint: tuple[StyleAndTextTuples, StyleAndTextTuples] | None = None,
        toast: tuple[str, str] | None = None,
    ) -> StyleAndTextTuples:
        """Fit the context and inline hints below the input frame."""

        repo_display, branch = _get_git_info_cached()
        work_dir = active_work_dir()
        cwd_name = work_dir.name or str(work_dir)
        dir_name = repo_display or cwd_name
        # The prompt bar names the model that actually runs: the session's
        # stored selector can be one that fell back to the main model.
        current_model: str | None = None
        if self._get_active_model_name is not None:
            with contextlib.suppress(Exception):
                current_model = self._get_active_model_name()
        if not current_model and self._get_current_model_config_name is not None:
            with contextlib.suppress(Exception):
                current_model = self._get_current_model_config_name()
        if not current_model:
            with contextlib.suppress(Exception):
                config = load_config()
                main_candidates = config.iter_model_config_candidates(config.main_model)
                current_model = main_candidates[0].selector if main_candidates else None
        model_name = current_model.split("@", 1)[0] if current_model else None
        provider_name: str | None = None
        if self._get_current_model_provider_name is not None:
            with contextlib.suppress(Exception):
                provider_name = self._get_current_model_provider_name()
        effort: str | None = None
        if self._get_current_model_effort is not None:
            with contextlib.suppress(Exception):
                effort = self._get_current_model_effort()
        speed: str | None = None
        get_speed = getattr(self, "_get_current_model_speed", None)
        if get_speed is not None:
            with contextlib.suppress(Exception):
                speed = get_speed()

        repo_name = repo_display.rsplit("/", 1)[-1] if repo_display else cwd_name
        workspace = f" [{cwd_name}]" if repo_name != cwd_name else ""
        branch_suffix = f" ({branch})" if branch else ""
        fragments: StyleAndTextTuples = [("class:placeholder", prefix)]
        context_style = f"{CLASS_PROMPT_CONTEXT} italic"
        if not model_name and not running_hint:
            base: StyleAndTextTuples = [
                *fragments,
                (CLASS_PROMPT_CONTEXT, dir_name),
                (context_style, workspace + branch_suffix),
                *(fragment for hint in hints for fragment in hint),
            ]
            if toast is not None:
                toast_style, toast_msg = toast
                if width is None or fragment_list_width(base) + get_cwidth(f" · {toast_msg}") <= width:
                    base.append((toast_style, f" · {toast_msg}"))
                else:
                    cols = max(1, width - get_cwidth(prefix))
                    t_text = Text(toast_msg)
                    t_text.truncate(cols, overflow="ellipsis")
                    return [("", prefix), (toast_style, t_text.plain)]
            elif priority_hint is not None:
                full_hint, short_hint = priority_hint
                if width is None or fragment_list_width(base) + fragment_list_width(full_hint) <= width:
                    base.extend(full_hint)
                elif fragment_list_width(base) + fragment_list_width(short_hint) <= width:
                    base.extend(short_hint)
                else:
                    cols = max(1, width - get_cwidth(prefix))
                    short_plain = fragment_list_to_text(short_hint).removeprefix(" · ")
                    s_text = Text(short_plain)
                    s_text.truncate(cols, overflow="ellipsis")
                    return [("", prefix), (CLASS_META, s_text.plain)]
            return base
        model_label: str | None = None
        if model_name and self._get_model_label is not None:
            with contextlib.suppress(Exception):
                model_label = self._get_model_label()
        if model_name and self._get_provider_label is not None:
            with contextlib.suppress(Exception):
                provider_name = self._get_provider_label() or provider_name
        shown_model = model_label or model_name or ""
        model_style = "class:accent.blue"
        effort_info: StyleAndTextTuples = []
        speed_info: StyleAndTextTuples = []
        provider_info: StyleAndTextTuples = []
        if model_name and effort and format_model_with_effort(model_name, effort) != model_name:
            effort_info = [(model_style, f" {effort}")]
        if model_name and speed and speed not in model_name.split(":")[1:]:
            speed_info = [(CLASS_META, " "), ("class:accent.yellow", speed)]
        if model_name and provider_name:
            provider_info = [(CLASS_PROMPT_CONTEXT, f" via {provider_name}")]

        separator = " > " if shown_model else ""
        inline_fields = [provider_info, effort_info, speed_info, *hints]
        remaining = width - get_cwidth(prefix) if width is not None else None
        if remaining is not None and remaining <= 0:
            return fragments
        model_width = get_cwidth(shown_model)
        hint_separator = " · "
        min_priority_width = 0
        if toast is not None:
            min_priority_width = get_cwidth(f"{hint_separator}{toast[1]}")
        elif priority_hint is not None:
            min_priority_width = fragment_list_width(priority_hint[1])
        running_info: StyleAndTextTuples = []
        if running_hint:
            if remaining is not None:
                separator_width = get_cwidth(hint_separator)
                model_budget = model_width + separator_width if shown_model else 0
                hint_width = get_cwidth(running_hint)
                # Drop the action before clipping the model or mode/toast, reserving the clock and key first.
                if hint_width + model_budget + min_priority_width > remaining and running_hint.endswith(
                    STATUS_HINT_TEXT
                ):
                    running_hint = running_hint.removesuffix(STATUS_HINT_TEXT) + STATUS_HINT_TEXT.split()[0]
                    hint_width = get_cwidth(running_hint)
                if hint_width + separator_width >= remaining:
                    if hint_width > remaining:
                        running_hint = _truncate_line(running_hint.partition(hint_separator)[0], remaining)
                    return [*fragments, (CLASS_META, running_hint)]
                remaining -= hint_width + separator_width
            running_info = [(CLASS_META, hint_separator), (CLASS_META, running_hint)]

        kept_priority_hint: StyleAndTextTuples = []
        if remaining is not None:
            if shown_model and model_width > remaining:
                short_model = _truncate_line(shown_model, remaining)
                if short_model == "…" and get_cwidth(shown_model[0]) <= remaining:
                    short_model = shown_model[0]
                return [*fragments, (model_style, short_model), *running_info]

            remaining -= model_width
            # Allocate mode/toast right after model and running hint, before dropping repo/provider.
            if toast is not None:
                toast_style, toast_msg = toast
                full_toast = f" · {toast_msg}"
                if get_cwidth(full_toast) <= remaining:
                    kept_priority_hint = [(toast_style, full_toast)]
                    remaining -= get_cwidth(full_toast)
                elif not running_hint:
                    cols = max(1, (width or 0) - get_cwidth(prefix))
                    t_text = Text(toast_msg)
                    t_text.truncate(cols, overflow="ellipsis")
                    return [("", prefix), (toast_style, t_text.plain)]
                elif remaining >= get_cwidth(hint_separator) + 4:
                    avail = remaining - get_cwidth(hint_separator)
                    t_text = Text(toast_msg)
                    t_text.truncate(avail, overflow="ellipsis")
                    kept_priority_hint = [(toast_style, f"{hint_separator}{t_text.plain}")]
                    remaining = 0
            elif priority_hint is not None:
                full_hint, short_hint = priority_hint
                full_w = fragment_list_width(full_hint)
                short_w = fragment_list_width(short_hint)
                if full_w <= remaining:
                    kept_priority_hint = list(full_hint)
                    remaining -= full_w
                elif short_w <= remaining:
                    kept_priority_hint = list(short_hint)
                    remaining -= short_w
                elif remaining >= get_cwidth(hint_separator) + 4:
                    avail = remaining - get_cwidth(hint_separator)
                    short_plain = fragment_list_to_text(short_hint).removeprefix(hint_separator)
                    s_text = Text(short_plain)
                    s_text.truncate(avail, overflow="ellipsis")
                    kept_priority_hint = [(CLASS_META, f"{hint_separator}{s_text.plain}")]
                    remaining = 0
                elif not running_hint:
                    cols = max(1, (width or 0) - get_cwidth(prefix))
                    short_plain = fragment_list_to_text(short_hint).removeprefix(hint_separator)
                    s_text = Text(short_plain)
                    s_text.truncate(cols, overflow="ellipsis")
                    return [("", prefix), (CLASS_META, s_text.plain)]
            # Allocate whole fields by priority, then render them in their usual order.
            for index, field in enumerate(inline_fields):
                field_width = fragment_list_width(field)
                if field_width <= remaining:
                    remaining -= field_width
                else:
                    inline_fields[index] = []

            dir_budget = remaining - get_cwidth(separator)
            if get_cwidth(dir_name + workspace + branch_suffix) > dir_budget:
                workspace = ""
            if get_cwidth(dir_name + branch_suffix) > dir_budget:
                branch_suffix = ""
            if get_cwidth(dir_name) > dir_budget:
                dir_name = _truncate_line(repo_name, dir_budget)
                if dir_name == "…":
                    dir_name = ""
        elif toast is not None:
            toast_style, toast_msg = toast
            kept_priority_hint = [(toast_style, f" · {toast_msg}")]
        elif priority_hint is not None:
            kept_priority_hint = list(priority_hint[0])

        if dir_name:
            fragments.extend(
                [(CLASS_PROMPT_CONTEXT, dir_name), (context_style, workspace + branch_suffix), (CLASS_META, separator)]
            )
        provider_info, effort_info, speed_info, *kept_hints = inline_fields
        if shown_model:
            fragments.extend([(model_style, shown_model), *effort_info, *speed_info, *provider_info])
        fragments.extend(running_info if dir_name or shown_model else running_info[1:])
        for hint in kept_hints:
            fragments.extend(hint)
        fragments.extend(kept_priority_hint)
        return fragments

    def _is_bash_mode_active(self) -> bool:
        try:
            text = self._session.default_buffer.text
            return text.startswith(("!", "！"))
        except Exception:
            return False

    def _is_agent_running(self) -> bool:
        return self._agent_running

    def _is_btw_mode_active(self) -> bool:
        try:
            return self._is_agent_running() and self._session.default_buffer.text.startswith("/btw ")
        except Exception:
            return False

    def _take_resumed_buffer_text(self) -> str | None:
        """Pop text saved when the prompt was paused for a modal selector.

        This is the user's own unsent input, so it is restored unconditionally —
        including while the agent runs, where the prompt accepts queued input.
        """
        text = self._resumed_buffer_text
        self._resumed_buffer_text = None
        return text

    def _take_next_prefill_text(self) -> str | None:
        """Pop the interrupted turn's text, dropping it if it cannot be used now.

        A prefill that misses its prompt is discarded rather than deferred: a
        turn is running again, so restoring the text would turn it into a queued
        message, and keeping it around would resurface it on a later prompt.
        """
        text = self._next_prefill_text
        self._next_prefill_text = None
        if self._is_agent_running():
            return None
        return text

    def _get_prompt_message(self) -> FormattedText:
        style = (
            INPUT_PROMPT_RUNNING_STYLE
            if self._is_agent_running() and not self._is_btw_mode_active()
            else INPUT_PROMPT_STYLE
        )
        return FormattedText([(style, self._prompt_text)])

    def _get_rprompt_message(self) -> FormattedText:
        if not self._is_bash_mode_active():
            return FormattedText([])
        return FormattedText([(INPUT_PROMPT_BASH_STYLE, "(bash mode)")])

    def _setup_overlays(self) -> None:
        self._model_picker = ModelSelectOverlay(
            pointer="→",
            list_height=16,
            allow_save_default=True,
            on_select=self._handle_model_selected,
            get_reserved_rows=self._get_picker_reserved_rows,
        )
        self._task_picker = TaskBrowser(
            get_reserved_rows=self._get_picker_reserved_rows,
            on_select=self._select_task_choice,
            on_cancel=self.close_task_overlay,
        )
        self._history_picker = SelectOverlay[str](
            search_placeholder="search input history",
            on_select=self._replace_input_text,
            match_search_token=_history_matches,
            escape_clears_search=False,
            get_reserved_rows=self._get_picker_reserved_rows,
        )
        self._inline_picker = SelectOverlay[Any](
            list_height=20,
            on_select=self._resolve_inline_choice,
            on_cancel=lambda: self._resolve_inline_choice(None),
            get_reserved_rows=self._get_picker_reserved_rows,
        )
        self._shortcut_overlay = ShortcutHelpOverlay(get_reserved_rows=self._get_picker_reserved_rows)

        existing_kb = self._session.key_bindings
        if existing_kb is not None:
            self._session.key_bindings = merge_key_bindings(
                [existing_kb, *(overlay.key_bindings for overlay in self._overlays() if overlay is not None)]
            )

    def _overlays(self) -> tuple[SelectOverlay[Any] | ModelSelectOverlay | ShortcutHelpOverlay | None, ...]:
        return (
            self._model_picker,
            self._task_picker,
            self._history_picker,
            self._inline_picker,
            self._shortcut_overlay,
        )

    def _close_overlays(self) -> None:
        with set_app(self._session.app):
            for overlay in self._overlays():
                if overlay is not None:
                    overlay.close()
        if self._task_choice is not None and not self._task_choice.done():
            self._task_choice.set_result(None)
        self._resolve_inline_choice(None)

    def _resolve_inline_choice(self, value: Any) -> None:
        if self._inline_choice is not None and not self._inline_choice.done():
            self._inline_choice.set_result(value)

    async def choose_inline_option[T](
        self,
        message: str,
        items: list[SelectItem[T]],
        *,
        initial_value: T | None = None,
        pointer: str = "→",
        use_search_filter: bool = True,
        highlight_pointed_item: bool = True,
        item_style_transform: ItemStyleTransform | None = None,
    ) -> T | None:
        picker = self._inline_picker
        if picker is None or not items or not self._can_show_overlay():
            return None
        self._cancel_model_catalog_request()
        self._close_overlays()
        choice: asyncio.Future[T | None] = asyncio.get_running_loop().create_future()
        self._inline_choice = choice
        with set_app(self._session.app):
            picker.configure(
                pointer=pointer,
                use_search_filter=use_search_filter,
                highlight_pointed_item=highlight_pointed_item,
                item_style_transform=item_style_transform,
            )
            picker.set_content(message=message, items=items, initial_value=initial_value)
            if not picker.open():
                self._inline_choice = None
                self.show_toast("Terminal too small for picker")
                return None
            try:
                return await choice
            finally:
                if self._inline_choice is choice:
                    picker.close()
                    self._inline_choice = None

    def _replace_input_text(self, text: str) -> None:
        buffer = self._session.default_buffer
        buffer.save_to_undo_stack()
        buffer.set_document(Document(text))

    def _open_history_picker(self) -> None:
        picker = self._history_picker
        history = self._session.history
        if picker is None or not isinstance(history, _PasteAwareFileHistory):
            return
        entries = history.newest_entries()
        if not entries:
            self.show_toast("No input history yet")
            return
        width = max(1, self._session.app.output.get_size().columns - 7)
        items: list[SelectItem[str]] = []
        for entry in entries:
            preview = Text(" ".join(entry.split()))
            preview.truncate(width, overflow="ellipsis")
            items.append(SelectItem(title=[("class:msg", preview.plain + "\n")], value=entry, search_text=entry))
        self._cancel_model_catalog_request()
        picker.set_content(message="Input history", items=items)
        if not picker.open():
            self.show_toast("Terminal too small for picker")

    def _open_shortcut_help(self) -> None:
        if self._shortcut_overlay is not None:
            self._cancel_model_catalog_request()
            self._shortcut_overlay.open()

    def _request_external_editor(self) -> None:
        if self._external_editor_task is None or self._external_editor_task.done():
            self._external_editor_task = asyncio.create_task(self.open_external_editor())

    async def open_external_editor(self) -> None:
        try:
            command = _editor_command()
        except ValueError:
            self.show_toast("Invalid $EDITOR command")
            return
        if not command:
            self.show_toast("No $EDITOR found")
            return
        if not self._can_show_overlay() or self._is_picker_open():
            return

        resume = await self.pause_for_external_input()
        session_id = self._session_id
        original = Document(self._resumed_buffer_text or "", self._resumed_cursor_position)
        path: Path | None = None
        try:
            async with suspend_flicker_safe_stdout():
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".md", delete=False) as draft:
                    path = Path(draft.name)
                    draft.write(original.text)
                process = await asyncio.create_subprocess_exec(*command, str(path))
                try:
                    return_code = await process.wait()
                except asyncio.CancelledError:
                    with contextlib.suppress(ProcessLookupError):
                        process.kill()
                    await process.wait()
                    raise
                if return_code != 0:
                    self.show_toast(f"Editor exited with code {return_code}")
                    return

                edited = path.read_text(encoding="utf-8")
                if not original.text.endswith("\n"):
                    edited = edited.removesuffix("\n")
                if edited != original.text and self._session_id == session_id:
                    self._resumed_buffer_text = edited
                    self._resumed_cursor_position = len(edited)
                    self._editor_undo_document = original
                    self._flush_draft()
                    self.show_toast("Updated draft from editor")
        except FileNotFoundError:
            self.show_toast("No $EDITOR found")
        except (OSError, UnicodeError):
            self.show_toast("Could not edit draft")
        finally:
            if path is not None:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
            resume()

    def _select_task_choice(self, value: str) -> None:
        if self._task_choice is not None and not self._task_choice.done():
            self._task_choice.set_result(value)

    def close_task_overlay(self) -> None:
        if self._task_picker is not None:
            with set_app(self._session.app):
                self._task_picker.close()
        if self._task_choice is not None and not self._task_choice.done():
            self._task_choice.set_result(None)

    async def choose_task_action(
        self,
        heading: str,
        items: list[SelectItem[str]],
        *,
        text_entry: bool = False,
        browser_refresh: Callable[[TaskBrowser], Coroutine[object, object, None]] | None = None,
    ) -> str | None:
        while not self._session.app.is_running:
            if self._external_input_pause_count or self._exit_requested:
                return None
            await asyncio.sleep(0.01)
        if not self._can_show_overlay() or self._task_picker is None:
            return None
        picker = self._task_picker
        self._cancel_model_catalog_request()
        self._close_overlays()
        choice = asyncio.get_running_loop().create_future()
        self._task_choice = choice
        with set_app(self._session.app):
            picker.browsing = browser_refresh is not None
            picker.text_entry = text_entry
            picker.set_content(message=heading, items=items)
            if not picker.open():
                picker.browsing = False
                self._task_choice = None
                self.show_toast("Terminal too small for picker")
                return None
            refresh_task = asyncio.create_task(browser_refresh(picker)) if browser_refresh else None
            try:
                result = await choice
                return picker.input_text if text_entry and result is not None else result
            finally:
                if self._task_choice is choice:
                    picker.close()
                    picker.browsing = False
                    self._task_choice = None
                if refresh_task is not None:
                    refresh_task.cancel()
                    await asyncio.gather(refresh_task, return_exceptions=True)

    def _apply_layout_customizations(self) -> None:
        """Apply layout customizations after session is created."""
        # Make the Escape key feel responsive
        with contextlib.suppress(Exception):
            self._session.app.ttimeoutlen = 0.05
            self._session.app.timeoutlen = 0.05

        # Pace redraws so the invalidate storm while an agent streams
        # (spinner frames + stream tail + status lines each call invalidate)
        # coalesces into at most ~50fps instead of one full render per event.
        with contextlib.suppress(Exception):
            self._session.app.min_redraw_interval = 0.02

        # Key-press redraws flush straight into fd 1; under tty backpressure
        # (terminal not draining the pty) that blocking flush freezes the
        # event loop. Route renderer flushes through the non-blocking guard.
        with contextlib.suppress(Exception):
            install_renderer_flush_guard(self._session.app.output)

        # Keep completion popups left-aligned and customize completion rendering.
        with contextlib.suppress(Exception):
            customize_completion_menus(self._session.app.layout.container)
            remove_completion_menu_floats(self._session.app.layout.container)

        # Reserve more vertical space while overlays (selector, completion menu) are open.
        # prompt_toolkit's default multiline prompt caps out at ~9 lines.
        self._patch_prompt_height_for_overlays()

        # Ensure completion menu has default selection
        self._session.default_buffer.on_completions_changed += self._select_first_completion_on_open  # pyright: ignore[reportUnknownMemberType]
        self._session.default_buffer.on_text_changed += self._refresh_completion
        self._session.default_buffer.on_text_changed += self._schedule_draft_save
        self._session.default_buffer.on_cursor_position_changed += self._clear_empty_completion

        self._install_bottom_windows()
        app = self._session.app
        app.before_render += lambda _: self._bottom_bar.begin_frame(app.output.get_size().columns)
        app.after_render += lambda _: self._bottom_bar.end_frame()

        last_control_invalidation = -1

        def invalidate_control(_sender: object) -> None:
            nonlocal last_control_invalidation
            if not app.invalidated or last_control_invalidation != app.render_counter:
                last_control_invalidation = app.render_counter
                app.invalidate()

        def update_invalidate_events() -> None:
            events = list(
                dict.fromkeys(
                    event for control in app.layout.find_all_controls() for event in control.get_invalidate_events()
                )
            )
            for event in app._invalidate_events:
                if event not in events:
                    event -= invalidate_control
            for event in events:
                if event not in app._invalidate_events:
                    event += invalidate_control
            app._invalidate_events = events

        # Application also removes these handlers when the prompt stops.
        app._invalidate_handler = invalidate_control  # ty: ignore[invalid-assignment]
        app._update_invalidate_events = update_invalidate_events  # ty: ignore[invalid-assignment]

    def _install_bottom_windows(self) -> None:
        root = self._session.app.layout.container
        input_window = _find_window_for_buffer(root, self._session.default_buffer)
        if input_window is None or not isinstance(input_window.content, BufferControl):
            raise RuntimeError("Cannot install bottom layout: prompt input window was not found")
        processors = input_window.content.input_processors or []
        input_window.content.input_processors = [*processors, InputHighlightProcessor(), _BtwPlaceholderProcessor()]
        bar_containers = self._bottom_bar.build_containers()
        input_top_rule = Window(
            content=FormattedTextControl(self._get_input_top_rule_fragments),
            height=1,
            dont_extend_height=True,
        )
        input_bottom_rule = Window(
            content=FormattedTextControl(self._get_input_bottom_rule_fragments),
            height=1,
            dont_extend_height=True,
        )
        completion_panel = Window(
            content=FormattedTextControl(self._get_completion_panel_fragments),
            height=self._get_completion_panel_height,
            dont_extend_height=True,
        )
        input_footer = Window(
            content=FormattedTextControl(self._get_input_footer_fragments),
            height=self._get_input_footer_height,
            dont_extend_height=True,
        )
        dynamic_panels: list[Container] = [
            ConditionalContainer(completion_panel, filter=Condition(self._is_completion_panel_visible))
        ]
        dynamic_panels.extend(overlay.container for overlay in self._overlays() if overlay is not None)
        self._session.app.layout.container = HSplit(
            [
                *bar_containers,
                ConditionalContainer(input_top_rule, filter=Condition(lambda: self._get_input_rule_height() > 0)),
                root,
                ConditionalContainer(input_bottom_rule, filter=Condition(lambda: self._get_input_rule_height() > 0)),
                *dynamic_panels,
                ConditionalContainer(input_footer, filter=Condition(lambda: self._get_input_footer_height() > 0)),
            ],
            align=VerticalAlign.BOTTOM,
        )

    def _get_input_top_rule_fragments(self) -> StyleAndTextTuples:
        return self._get_input_bottom_rule_fragments()

    def _get_input_bottom_rule_fragments(self) -> StyleAndTextTuples:
        try:
            columns = get_app().output.get_size().columns
        except Exception:
            columns = 80
        style = INPUT_RULE_BTW_STYLE if self._is_btw_mode_active() else CLASS_LINES
        return [(style, "─" * max(1, columns))]

    def _enter_accepts_completion(self) -> bool:
        buffer = self._session.default_buffer
        state = buffer.complete_state
        return (
            state is not None
            and bool(state.completions)
            and not self._is_bash_mode_active()
            and not completion_submits_on_enter(buffer)
        )

    def _running_input_hint_lines(self, columns: int, rows: int) -> list[StyleAndTextTuples]:
        if not self._agent_running:
            return []

        # Leave space for the editor, its rules, the context and status rows.
        hint_rows = rows - 6 - _INPUT_HEIGHT_SAFETY_ROWS - len(self._bottom_bar.metadata_footer_lines)
        if hint_rows <= 0:
            return []
        buffer = self._session.default_buffer
        state = buffer.complete_state
        if state is not None and state.completions:
            return []
        btw = self._is_btw_mode_active()
        draft = buffer.text.strip()
        question_hint = _side_question_hint(draft)
        hints: list[tuple[str, str]] = []
        if question_hint is not None:
            if question_hint:
                hints.append(("enter", "ask"))
        elif not (requires_client_dispatch(draft) or is_exit_input(draft)):
            hints.append(("alt-enter", "task end"))
        if btw:
            hints.append(("tab", "task input"))
        elif question_hint is None:
            hints.append(("tab", "side question"))

        lines: list[StyleAndTextTuples] = []
        for key, label in hints:
            hint: StyleAndTextTuples = [("class:accent.cyan", key), (CLASS_PROMPT_CONTEXT, f" {label}")]
            if lines and fragment_list_width(lines[-1]) + get_cwidth(" · ") + fragment_list_width(hint) <= columns:
                lines[-1].extend([(CLASS_META, " · "), *hint])
            else:
                lines.append(hint)
        return lines[:hint_rows]

    def _get_input_footer_fragments(self) -> StyleAndTextTuples:
        if self._is_picker_open():
            return []
        size = get_app().output.get_size()
        width = size.columns
        if self._toast is not None and self._toast_deadline is not None:
            remaining = self._toast_deadline - time.monotonic()
            if remaining <= 0:
                self.clear_toast()
            elif self._toast_timer is None:
                with contextlib.suppress(RuntimeError):
                    self._toast_timer = asyncio.get_running_loop().call_later(remaining, self.clear_toast)
        columns = max(1, width - L0_CONTENT_INDENT)
        accepts_completion = self._enter_accepts_completion()
        if self._toast is not None:
            fragments = self._build_prompt_context_fragments(
                prefix=L0_CONTENT_PAD,
                width=width,
                running_hint=self._bottom_bar.running_separator_label,
                toast=self._toast,
            )
        else:
            hints: list[StyleAndTextTuples] = []
            if accepts_completion:
                hints.append([(CLASS_META, " · enter to accept")])
            elif not self._agent_running:
                hint = _side_question_hint(self._session.default_buffer.text)
                if hint != "":
                    hints.append([(CLASS_META, f" · {hint or 'enter to send'}")])
            mode_hint = self._transcript_detail.footer_hint if self._transcript_detail is not None else None
            priority_hint: tuple[StyleAndTextTuples, StyleAndTextTuples] | None = None
            if mode_hint is not None:
                full, short = mode_hint
                priority_hint = ([(CLASS_META, f" · {full}")], [(CLASS_META, f" · {short}")])
            fragments = self._build_prompt_context_fragments(
                prefix=L0_CONTENT_PAD,
                width=width,
                running_hint=self._bottom_bar.running_separator_label,
                hints=tuple(hints),
                priority_hint=priority_hint,
            )
        if self._agent_running and not accepts_completion:
            for line in self._running_input_hint_lines(columns, size.rows):
                fragments.extend([("", "\n"), ("", L0_CONTENT_PAD), *line])
        for line in self._bottom_bar.metadata_footer_lines:
            metadata = Text(line)
            metadata.truncate(columns, overflow="ellipsis")
            fragments.extend([("", "\n"), (CLASS_METADATA_FOOTER, f"{L0_CONTENT_PAD}{metadata.plain}")])
        return fragments

    def _get_input_footer_height(self) -> int:
        if self._compact_picker_layout():
            return 0
        if self._is_picker_open():
            return 1
        metadata_rows = len(self._bottom_bar.metadata_footer_lines)
        if not self._agent_running:
            return 1 + max(1, metadata_rows)
        size = get_app().output.get_size()
        columns = max(1, size.columns - L0_CONTENT_INDENT)
        hint_rows = len(self._running_input_hint_lines(columns, size.rows))
        return 1 + max(1, hint_rows + metadata_rows)

    def _get_input_rule_height(self) -> int:
        return 0 if self._compact_picker_layout() else 1

    def _compact_picker_layout(self) -> bool:
        if not self._is_picker_open():
            return False
        try:
            return get_app().output.get_size().rows <= 10
        except Exception:
            return False

    def _is_picker_open(self) -> bool:
        return any(overlay is not None and overlay.is_open for overlay in self._overlays())

    def _is_completion_active(self) -> bool:
        try:
            return (
                self._session.default_buffer.complete_state is not None
                or self._empty_completion_document == self._session.default_buffer.document
                or self._pending_completion_document == self._session.default_buffer.document
            ) and self._current_completion_context() is not None
        except Exception:
            return False

    def _is_completion_panel_visible(self) -> bool:
        if self._is_picker_open():
            return False
        completions, _selected_index = self._get_completion_panel_snapshot()
        return bool(completions) or self._is_completion_active()

    def _get_completion_panel_snapshot(self) -> tuple[list[Completion], int | None]:
        try:
            state = self._session.default_buffer.complete_state
            text_before = self._session.default_buffer.document.text_before_cursor
        except Exception:
            return [], None
        if state is None and self._pending_completion_document != self._session.default_buffer.document:
            return [], None
        # This snapshot is requested several times per rendered frame
        # (visibility filter, window height, fragments, reserved input rows),
        # and the cached-panel fallback below runs to_plain_text over every
        # completion entry. Memoize per (state, selection, input) key so each
        # distinct UI state pays the cost once. The completion count is part
        # of the key because ThreadedCompleter appends to the same
        # CompletionState in place while results stream in.
        cache_key = (
            id(state),
            len(state.completions) if state else 0,
            getattr(state, "complete_index", None),
            text_before,
        )
        cached_snapshot = self._completion_panel_snapshot_cache
        if cached_snapshot is not None and cached_snapshot[0] == cache_key:
            return cached_snapshot[1]
        snapshot = self._compute_completion_panel_snapshot(state)
        self._completion_panel_snapshot_cache = (cache_key, snapshot)
        return snapshot

    def _compute_completion_panel_snapshot(self, state: CompletionState | None) -> tuple[list[Completion], int | None]:
        if state is not None and state.completions:
            completions = list(state.completions)
            context = self._current_completion_context()
            if context is not None:
                self._last_completion_panel_completions = tuple(completions)
                self._last_completion_panel_selected_index = state.complete_index
                self._last_completion_panel_context_key = context[0]
            return completions, state.complete_index

        cached = self._filter_cached_completion_panel()
        if not cached:
            return [], None
        selected_index = self._last_completion_panel_selected_index
        if selected_index is not None:
            selected_index = max(0, min(selected_index, len(cached) - 1))
        return cached, selected_index

    def _filter_cached_completion_panel(self) -> list[Completion]:
        cached = list(self._last_completion_panel_completions)
        if not cached:
            return []

        context = self._current_completion_context()
        if context is None:
            return []
        context_key, fragment = context
        if context_key != self._last_completion_panel_context_key:
            return []
        if not fragment:
            return cached

        return [completion for completion in cached if cached_completion_matches(completion, context_key, fragment)]

    def _current_completion_context(self) -> tuple[str, str] | None:
        try:
            document = self._session.default_buffer.document
            text_before = document.text_before_cursor
            line_before = document.current_line_before_cursor
        except Exception:
            return None

        slash_match = re.search(r"^\s*(?P<prefix>//|/)(?P<frag>[^\s/]*)$", line_before)
        if slash_match and self._is_current_line_at_effective_start(text_before):
            prefix = slash_match.group("prefix")
            return f"slash:{prefix}", slash_match.group("frag").lower()

        skill_match = SKILL_TOKEN_PATTERN.search(line_before)
        if skill_match:
            prefix = skill_match.group("prefix")
            return f"skill:{prefix}", skill_match.group("frag").lower()

        at_match = AT_TOKEN_PATTERN.search(text_before)
        if at_match:
            frag = at_match.group("frag")
            if frag.startswith('"'):
                frag = frag[1:]
                if frag.endswith('"'):
                    frag = frag[:-1]
            return "at", frag.lower()

        return None

    def _is_current_line_at_effective_start(self, text_before: str) -> bool:
        last_newline = text_before.rfind("\n")
        preceding = "" if last_newline < 0 else text_before[: last_newline + 1]
        return preceding.strip() == ""

    def _get_completion_panel_height(self) -> int:
        if self._is_picker_open():
            return 0
        completions, _selected_index = self._get_completion_panel_snapshot()
        if not completions and not self._is_completion_active():
            self._completion_panel_rows = 0
            return 0
        height = min(10, max(1, len(completions)))
        context = self._current_completion_context()
        if (
            self._pending_completion_document == self._session.default_buffer.document
            and context is not None
            and context[0] == self._last_completion_panel_context_key
        ):
            height = max(height, self._completion_panel_rows)
        self._completion_panel_rows = height
        try:
            rows = get_app().output.get_size().rows
        except Exception:
            return height
        # A popup may shrink, but it must leave room for the prompt, rules,
        # footer, and the bar's main status row.
        return min(height, max(0, rows - 1 - 2 - self._get_input_footer_height() - 2 - _INPUT_HEIGHT_SAFETY_ROWS))

    def _get_completion_panel_fragments(self) -> StyleAndTextTuples:
        completions, selected_index = self._get_completion_panel_snapshot()
        if not completions and self._empty_completion_document != self._session.default_buffer.document:
            return []
        try:
            columns = get_app().output.get_size().columns
        except Exception:
            columns = 80
        return build_completion_panel_fragments(
            completions,
            selected_index=selected_index,
            width=columns,
            max_height=self._get_completion_panel_height(),
        )

    def _patch_prompt_height_for_overlays(self) -> None:
        root = self._session.app.layout.container
        input_window = _find_window_for_buffer(root, self._session.default_buffer)
        if input_window is None:
            raise RuntimeError("Cannot set prompt height: prompt input window was not found")

        original_height = input_window.height

        # Keep the idle prompt compact. Grow with input or placeholder text;
        # completions and selectors render below the input frame.
        base_rows = 1

        def _height():  # type: ignore[no-untyped-def]
            try:
                original_height_value = original_height() if callable(original_height) else original_height  # ty: ignore[call-top-callable]
            except Exception:
                original_height_value = None
            original_min = 0
            if isinstance(original_height_value, Dimension):
                original_min = int(original_height_value.min)
            elif isinstance(original_height_value, int):
                original_min = int(original_height_value)

            try:
                size = get_app().output.get_size()
                rows = size.rows
                columns = size.columns
            except Exception:
                rows = 0
                columns = 80

            # Grow with content, counting both explicit newlines and soft wraps.
            content_rows = self._estimate_input_visual_rows(columns)
            target_rows = max(base_rows, content_rows)

            # Cap to the space left after the bottom layout has reserved
            # its dynamic rows. A recalled multi-line history entry can be
            # much taller than the terminal; the input window should scroll
            # instead of making the full HSplit impossible to fit.
            desired = max(original_min, target_rows)
            if rows > 0:
                desired = min(desired, self._get_max_input_window_rows(rows))
            desired = max(1, desired)

            return Dimension(min=1, preferred=desired, max=desired)

        input_window.height = _height

    def _get_max_input_window_rows(self, terminal_rows: int) -> int:
        reserved_rows = self._get_reserved_non_input_rows()
        return max(1, terminal_rows - reserved_rows - _INPUT_HEIGHT_SAFETY_ROWS)

    def _get_bottom_bar_budget(self) -> int | None:
        try:
            rows = get_app().output.get_size().rows
        except Exception:
            return None
        # Reserve the editor, its two rules, footer, completion panel, and
        # selector chrome plus one choice. The selector's list can then grow
        # only from genuinely free space.
        picker_rows = 5 if self._is_picker_open() else 0
        safety_rows = 0 if picker_rows else _INPUT_HEIGHT_SAFETY_ROWS
        return max(
            0,
            rows
            - 1
            - 2 * self._get_input_rule_height()
            - self._get_input_footer_height()
            - self._get_completion_panel_height()
            - picker_rows
            - safety_rows,
        )

    def _get_reserved_non_input_rows(self) -> int:
        input_rule_rows = 2 * self._get_input_rule_height()
        return (
            self._bottom_bar.reserved_layout_rows()
            + input_rule_rows
            + self._get_completion_panel_height()
            + self._get_input_footer_height()
        )

    def _get_picker_reserved_rows(self) -> int:
        """Rows the REPL layout occupies around the model picker overlay.

        The overlay subtracts these from the terminal height so its list
        shrinks on short terminals instead of pushing the layout past the
        screen, which prompt_toolkit renders as "Window too small...".
        """
        input_rows = 1
        with contextlib.suppress(Exception):
            size = get_app().output.get_size()
            input_rows = min(
                self._estimate_input_visual_rows(size.columns),
                self._get_max_input_window_rows(size.rows),
            )
        return self._get_reserved_non_input_rows() + max(1, input_rows)

    def _estimate_input_visual_rows(self, columns: int) -> int:
        document = None
        try:
            document = self._session.default_buffer.document
            text = document.text
        except Exception:
            text = ""

        if not text:
            text = to_plain_text(self._build_placeholder())

        prompt_width = max(get_cwidth(self._prompt_text), get_cwidth(L0_CONTENT_PAD))
        available = max(1, columns - prompt_width)
        rows = 0
        for lineno, line in enumerate(text.split("\n")):
            if document is not None and document.text:
                cursor = document.cursor_position_col if lineno == document.cursor_position_row else None
                line = fold_input_markers(line, cursor)
            rows += 1
            column = 0
            for char in line:
                width = min(get_cwidth(char), available)
                if column + width > available:
                    rows += 1
                    column = 0
                column += width
        return max(1, rows)

    def _select_first_completion_on_open(self, buf) -> None:  # type: ignore[no-untyped-def]
        """Default to selecting the first completion without inserting it."""
        try:
            state = buf.complete_state  # type: ignore[reportUnknownMemberType]
            if state is None:
                return
            if not state.completions:  # type: ignore[reportUnknownMemberType]
                return
            self._empty_completion_document = None
            if state.complete_index is None:  # type: ignore[reportUnknownMemberType]
                state.complete_index = 0  # type: ignore[reportUnknownMemberType]
                with contextlib.suppress(Exception):
                    self._session.app.invalidate()
        except Exception:
            return

    def _remember_empty_completion(self, document: Document) -> None:
        buffer = self._session.default_buffer
        state = buffer.complete_state
        if state is not None and state.original_document == document and buffer.document == document:
            # prompt_toolkit clears empty states after the final callback.
            self._empty_completion_document = document
            self._last_completion_panel_completions = ()
            self._completion_panel_snapshot_cache = None

    def _refresh_completion(self, buffer: Buffer) -> None:
        self._empty_completion_document = None
        if self._current_completion_context() is None:
            self._pending_completion_document = None
            self._clear_empty_completion(buffer)
            return
        self._pending_completion_document = buffer.document
        if self._completion_task is not None and not self._completion_task.done():
            return

        async def complete() -> None:
            if self._pending_completion_document == buffer.document and self._current_completion_context() is not None:
                await buffer._async_completer(complete_event=CompleteEvent(completion_requested=True))

        self._completion_task = self._session.app.create_background_task(complete())

    def _completion_finished(self, document: Document, completed: bool) -> None:
        buffer = self._session.default_buffer
        pending = self._pending_completion_document
        if pending is None:
            return
        if (
            pending != buffer.document
            or self._current_completion_context() is None
            or (pending == document and completed)
        ):
            self._pending_completion_document = None
            if pending == document and completed and self._completion_panel_rows > 1:
                final_rows = min(10, max(1, len(buffer.complete_state.completions) if buffer.complete_state else 0))
                if final_rows != self._completion_panel_rows:
                    self._invalidate_app()
        elif buffer.complete_state is None:
            self._refresh_completion(buffer)

    def _clear_empty_completion(self, buffer: Buffer) -> None:
        # Text edits also fire a cursor event for the same document.
        if self._pending_completion_document == buffer.document:
            return
        self._empty_completion_document = None
        self._pending_completion_document = None
        if self._completion_task is not None:
            self._completion_task.cancel()
            self._completion_task = None
        if self._current_completion_context() is None:
            self._last_completion_panel_completions = ()
            self._completion_panel_rows = 0
            self._completion_panel_snapshot_cache = None

    def _mark_queued_edit_active(self, _text: str) -> None:
        self._queued_edit_active = True

    # -------------------------------------------------------------------------
    # Model picker
    # -------------------------------------------------------------------------

    def _cancel_model_catalog_request(self) -> None:
        if self._model_catalog_task is not None:
            self._model_catalog_task.cancel()

    def _can_show_overlay(self) -> bool:
        return (
            self._prompt_active
            and self._session.app.is_running
            and not self._session.app.is_done
            and not self._exit_requested
            and not self._external_input_pause_count
        )

    def _can_open_model_picker(self) -> bool:
        return self._model_picker is not None and self._can_show_overlay() and not self._is_picker_open()

    def _open_model_picker(self) -> None:
        if self._get_model_catalog is None or not self._can_open_model_picker():
            return
        if self._model_catalog_task is not None and not self._model_catalog_task.done():
            return
        self._model_catalog_task = self._session.app.create_background_task(self._load_model_picker())

    def _request_cycle_effort(self) -> None:
        if self._on_cycle_effort is None or not self._can_show_overlay() or self._is_picker_open():
            return
        callback = self._on_cycle_effort

        async def _run() -> None:
            await callback()

        self._session.app.create_background_task(_run())

    async def _load_model_picker(self) -> None:
        try:
            if self._get_model_catalog is None:
                return
            catalog = await self._get_model_catalog()
            if catalog is None or not self._can_open_model_picker():
                return
            if not catalog.models or self._model_picker is None:
                return
            initial_effort: str | None = None
            if self._get_current_model_effort is not None:
                with contextlib.suppress(Exception):
                    initial_effort = self._get_current_model_effort()
            initial_speed: str | None = None
            get_speed = getattr(self, "_get_current_model_speed", None)
            if get_speed is not None:
                with contextlib.suppress(Exception):
                    initial_speed = get_speed()

            active_selector: str | None = None
            if self._get_active_model_name is not None and self._get_current_model_provider_name is not None:
                with contextlib.suppress(Exception):
                    active_name = self._get_active_model_name()
                    active_provider = self._get_current_model_provider_name()
                    if active_name and active_provider:
                        active_selector = f"{active_name}@{active_provider}"
            initial_raw: str | None = None
            if active_selector is None and self._get_current_model_config_name is not None:
                with contextlib.suppress(Exception):
                    initial_raw = self._get_current_model_config_name()
            initial_selector = active_selector or initial_raw
            available_by_selector = {m.selector: m for m in catalog.models}
            if initial_raw and initial_raw not in available_by_selector:
                # Strip modifier tokens (e.g. model:high:fast@provider -> model@provider)
                # purely from catalog metadata without touching local config files.
                base_part, sep, provider_part = initial_raw.rpartition("@")
                if not sep:
                    base_part, provider_part = initial_raw, ""
                tokens = base_part.split(":")
                matched_entry = None
                for cut in range(len(tokens), 0, -1):
                    candidate_base = ":".join(tokens[:cut])
                    candidate_selector = f"{candidate_base}@{provider_part}" if provider_part else candidate_base
                    if candidate_selector in available_by_selector:
                        matched_entry = available_by_selector[candidate_selector]
                        break
                    if not provider_part:
                        matches = [m for m in catalog.models if m.model_name == candidate_base]
                        if len(matches) == 1:
                            matched_entry = matches[0]
                            break
                if matched_entry is not None:
                    initial_selector = matched_entry.selector
                    mods = tokens[len(matched_entry.model_name.split(":")) :]
                    for mod in mods:
                        if initial_effort is None and mod in matched_entry.supported_efforts:
                            initial_effort = mod
                        elif initial_speed is None and mod in matched_entry.supported_speeds:
                            initial_speed = mod

            self._model_picker.set_content(
                models=catalog.models,
                message="Switch Model",
                initial_selector=initial_selector,
                initial_effort=initial_effort,
                initial_speed=initial_speed,
                model_efforts=catalog.model_efforts,
                allow_save_default=True,
            )
            if not self._model_picker.open():
                self.show_toast("Terminal too small for picker")
        finally:
            self._model_catalog_task = None

    async def _handle_model_selected(self, result: ModelSelectionResult) -> None:
        if self._on_change_model is None:
            return
        await self._on_change_model(result)

    # -------------------------------------------------------------------------
    # InputProviderABC implementation
    # -------------------------------------------------------------------------

    async def start(self) -> None:
        # Read the clipboard only on explicit paste; polling macOS helpers can
        # repeatedly register a second terminal icon in the Dock.
        pass

    async def stop(self) -> None:
        self._flush_draft()
        self._close_overlays()
        if self._external_editor_task is not None:
            self._external_editor_task.cancel()
            await asyncio.gather(self._external_editor_task, return_exceptions=True)
        self.clear_toast()
        self._cancel_model_catalog_request()
        self._bottom_bar.stop()

    @override
    async def iter_inputs(self) -> AsyncIterator[UserInputPayload]:
        # Clear any kitty keyboard-protocol flags leaked into the terminal by
        # a previous program; the REPL expects legacy key encoding. Terminals
        # without kitty protocol silently ignore the sequence.
        follow_color_scheme = self._on_color_scheme_change is not None
        with contextlib.suppress(Exception):
            sys.stdout.write(KITTY_KEYBOARD_RESET)
            if follow_color_scheme:
                sys.stdout.write(COLOR_SCHEME_REPORT_ENABLE)
            sys.stdout.flush()

        try:
            # Keep one StdoutProxy alive for the entire input session instead of
            # rebuilding it on every prompt_async iteration. The proxy's close()
            # joins its background flush thread, which can block up to
            # ``sleep_between_writes`` seconds waiting for the throttle sleep to
            # finish — that delay was visible as an empty input area between a
            # steering submission and the next prompt being rendered.
            with flicker_safe_patch_stdout():
                async with contextlib.aclosing(self._iter_inputs_inner()) as inputs:
                    async for payload in inputs:
                        yield payload
        finally:
            # Leaving the mode set would spray CSI ? 997 reports into the
            # shell on every later theme switch.
            if follow_color_scheme:
                with contextlib.suppress(Exception):
                    stream = getattr(sys, "__stdout__", None) or sys.stdout
                    stream.write(COLOR_SCHEME_REPORT_DISABLE)
                    stream.flush()

    async def _iter_inputs_inner(self) -> AsyncGenerator[UserInputPayload]:
        prompt_task = asyncio.create_task(self._run_prompt())
        try:
            while True:
                submitted = await self._submitted_inputs.get()
                if isinstance(submitted, BaseException):
                    raise submitted
                if submitted is None:
                    await prompt_task
                    if self._exit_requested or self._ended_by_tty_eof:
                        return
                    # Ctrl-D/Ctrl-C may submit an exit confirmation which the user cancels.
                    prompt_task = asyncio.create_task(self._run_prompt())
                    continue
                if self._exit_requested:
                    return
                if isinstance(submitted, _SubmittedInput):
                    if (
                        submitted.session_id is not None
                        and self._session_id is not None
                        and submitted.session_id != self._session_id
                    ):
                        if submitted.payload.text.strip() and self._draft_store is not None:
                            existing = self._draft_store.load(submitted.session_id)
                            parts = [submitted.payload.text, *([existing] if existing else [])]
                            self._draft_store.save(submitted.session_id, "\n\n".join(parts))
                        continue
                    payload = submitted.payload
                else:
                    payload = submitted
                if self._post_prompt is not None:
                    with contextlib.suppress(Exception):
                        self._post_prompt()

                line = expand_paste_markers(payload.text)
                line = convert_dropped_text(line, cwd=active_work_dir())
                images = extract_images_from_text(line)
                yield UserInputPayload(
                    text=line, images=images or None, queued_edit=payload.queued_edit, delivery=payload.delivery
                )
        finally:
            self._flush_draft()
            prompt_task.cancel()
            await asyncio.gather(prompt_task, return_exceptions=True)

    def _accept_input(self, buffer: Buffer) -> bool:
        stripped = buffer.text.strip()
        self._cancel_draft_timer()
        if self._session_id is not None and self._draft_store is not None:
            self._draft_store.clear(self._session_id)
        if is_exit_input(stripped) or has_standalone_command(stripped):
            # Standalone commands and exit confirmation need exclusive stdin.
            self._prompt_result_follow_up = self._follow_up_submission
            self._session.app.exit(result=buffer.text)
            return True
        self._submitted_inputs.put_nowait(
            _SubmittedInput(
                UserInputPayload(
                    text=buffer.text,
                    queued_edit=self._queued_edit_active,
                    delivery="follow_up" if self._follow_up_submission else "steering",
                ),
                self._session_id,
            )
        )
        self._prompt_suggestion = None
        self._queued_edit_active = False
        # Buffer.validate_and_handle saves history and resets only the editor.
        return False

    async def _run_prompt(self) -> None:
        try:
            await self._run_prompt_loop()
        except (Exception, KeyboardInterrupt) as exc:
            self._submitted_inputs.put_nowait(exc)
        finally:
            self._submitted_inputs.put_nowait(None)

    async def _run_prompt_loop(self) -> None:
        while True:
            await self._external_input_resume_event.wait()
            if self._exit_requested:
                return
            self._ended_by_tty_eof = False
            if self._pre_prompt is not None:
                with contextlib.suppress(Exception):
                    self._pre_prompt()

            # Keep ANSI escape sequences intact while prompt_toolkit is active.
            # This allows Rich-rendered panels (e.g. WelcomeEvent) to display with
            # proper styling instead of showing raw escape codes.
            if self._on_prompt_start is not None:
                with contextlib.suppress(Exception):
                    self._on_prompt_start()
            prompt_paused = False
            line = ""
            queued_edit = False
            try:
                await wait_for_terminal_output(self._session.app.output)
                if self._external_input_pause_count > 0 or not self._external_input_resume_event.is_set():
                    prompt_paused = True
                    continue
                if self._exit_requested:
                    return
                self._prompt_active = True
                # Take both so neither can linger into a later prompt; the
                # user's own restored text wins over an interrupt prefill.
                resumed_text = self._take_resumed_buffer_text()
                prefill_text = self._take_next_prefill_text()
                default_text = resumed_text if resumed_text is not None else prefill_text
                if default_text is None and self._session_id is not None and self._draft_store is not None:
                    default_text = self._draft_store.load(self._session_id)
                editor_undo, self._editor_undo_document = self._editor_undo_document, None
                if editor_undo is not None and resumed_text is not None:
                    self._resumed_cursor_position = None
                    line = await self._session.prompt_async(
                        message=self._get_prompt_message,
                        default=editor_undo,
                        pre_run=lambda text=resumed_text: self._replace_input_text(text),
                    )
                elif default_text is None:
                    line = await self._session.prompt_async(message=self._get_prompt_message)
                else:
                    default = (
                        Document(default_text, cursor_position=min(self._resumed_cursor_position, len(default_text)))
                        if resumed_text is not None and self._resumed_cursor_position is not None
                        else default_text
                    )
                    self._resumed_cursor_position = None
                    line = await self._session.prompt_async(message=self._get_prompt_message, default=default)
                queued_edit = self._queued_edit_active
            except _PromptPaused:
                prompt_paused = True
            except (_UserCtrlDExit, KeyboardInterrupt):
                self._flush_draft()
                if not self._exit_as_input:
                    raise
                line = "exit"
            except EOFError:
                self._flush_draft()
                if self._exit_requested:
                    return
                self._ended_by_tty_eof = True
                if not self._exit_as_input:
                    raise
                return
            finally:
                self._prompt_active = False
                self._close_overlays()
                self._cancel_model_catalog_request()
                pause_waiter = self._prompt_pause_waiter
                self._prompt_pause_waiter = None
                if pause_waiter is not None and not pause_waiter.done():
                    pause_waiter.set_result(None)
                # A submission invalidates the pending suggestion. Runtime
                # will push a fresh one after the next task finishes.
                if not prompt_paused:
                    self._prompt_suggestion = None
                    self._queued_edit_active = False
                if self._on_prompt_end is not None:
                    with contextlib.suppress(Exception):
                        self._on_prompt_end()
            if self._exit_requested:
                return
            if prompt_paused:
                continue
            follow_up, self._prompt_result_follow_up = self._prompt_result_follow_up, False
            self._submitted_inputs.put_nowait(
                _SubmittedInput(
                    UserInputPayload(
                        text=line, queued_edit=queued_edit, delivery="follow_up" if follow_up else "steering"
                    ),
                    self._session_id,
                )
            )
            return

    # Note: Mouse support is intentionally disabled at the PromptSession
    # level so that terminals retain their native scrollback behavior.
