"""Interactive TUI with an owned local Runtime and serialized event display.

The process owns execution, child tasks, interactions and shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import shutil
import signal
import subprocess
import sys
from collections.abc import AsyncGenerator, Callable, Coroutine
from pathlib import Path
from threading import Event
from typing import Any, cast
from uuid import uuid4

from klaude_code.agent.runtime.away_summary import AwaySummaryCoordinator
from klaude_code.app.process_lifecycle import cancel_on_termination
from klaude_code.app.session_lease import SessionInUseError, SessionLease
from klaude_code.config import load_config
from klaude_code.const import ProjectPaths, project_key_from_path
from klaude_code.log import DebugType, log, log_console, log_debug
from klaude_code.protocol import events, op, user_interaction
from klaude_code.protocol.llm_param import next_effort
from klaude_code.protocol.message import UserInputPayload
from klaude_code.protocol.model_catalog import ModelCatalog
from klaude_code.session.session import Session
from klaude_code.session.store import is_unused_session_directory
from klaude_code.tui.client import SessionInfoSnapshot
from klaude_code.tui.client.local import LocalRuntimeClient
from klaude_code.tui.command import (
    dispatch_command,
    get_command_info_list,
    has_background_command,
)
from klaude_code.tui.command.command_abc import Agent as CommandAgent
from klaude_code.tui.command.command_abc import CommandResult
from klaude_code.tui.command.registry import (
    command_switches_session,
    has_standalone_command,
    is_exit_input,
    requires_client_dispatch,
)
from klaude_code.tui.commands import PromptStatusLine
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme
from klaude_code.tui.diagnostics import diagnostic_phase
from klaude_code.tui.display import TUIDisplay
from klaude_code.tui.input.draft_store import SessionDraftStore
from klaude_code.tui.input.flicker_safe_stdout import settle_flicker_safe_stdout
from klaude_code.tui.input.key_bindings import has_explicit_queued_message_separator, split_queued_message_edit_text
from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput
from klaude_code.tui.input.pt_theme import CLASS_TOOL_RESULT, configure_pt_theme
from klaude_code.tui.terminal.color import is_light_terminal_background
from klaude_code.tui.terminal.control import install_sigint_interrupt
from klaude_code.tui.terminal.modal import collect_modal
from klaude_code.tui.terminal.model_selector import ModelSelectionResult, select_model_modal
from klaude_code.tui.terminal.program_resume import ProgramResumeReporter, ResumeToken
from klaude_code.tui.terminal.program_status import ProgramStatusReporter
from klaude_code.tui.terminal.selector import (
    DEFAULT_PICKER_STYLE,
    QuestionPrompt,
    SelectItem,
    select_one,
    select_questions,
)
from klaude_code.tui.terminal.title import update_terminal_title
from klaude_code.tui.workspace import set_active_work_dir


async def _consume_transcript_envelope(
    display: TUIDisplay,
    envelope: events.EventEnvelope,
    show_toast: Callable[[str], None] | None = None,
) -> None:
    toggle_diffs = isinstance(envelope.event, events.ToggleDiffDetailEvent)
    if toggle_diffs and not display.compact_transcript:
        # Full detail always expands diffs. Keep the preference in the same
        # display queue so the next compact render sees it.
        async def toggle_diff_preference() -> None:
            display._machine.toggle_diff_preference()
            if show_toast is not None:
                state = "expanded" if display.diffs_expanded else "folded"
                show_toast(f"Compact diffs preference: {state}")

        display._queue_display_change(toggle_diff_preference)
        return
    await display.consume_envelope(envelope)
    if show_toast is not None:
        if toggle_diffs:
            state = "expanded" if display.diffs_expanded else "folded"
            show_toast(f"Diffs & summaries {state}")
        elif isinstance(envelope.event, events.ToggleTranscriptDetailEvent):
            show_toast("Compact view" if display.compact_transcript else "Expanded view")


def _split_queue_edit_payload(user_input: UserInputPayload) -> tuple[UserInputPayload, ...]:
    if user_input.images:
        return (user_input,)
    should_split = user_input.queued_edit or has_explicit_queued_message_separator(user_input.text)
    if not should_split:
        return (user_input,)
    parts = split_queued_message_edit_text(user_input.text)
    if len(parts) == 1:
        return (user_input,)
    return tuple(UserInputPayload(text=text, delivery=user_input.delivery) for text in parts)


def _trash_unused_sessions(session_ids: set[str], work_dir: Path) -> None:
    project = ProjectPaths(project_key_from_path(work_dir))
    drafts = SessionDraftStore(project=project)
    if trash := shutil.which("trash"):
        command = [trash]
    elif gio := shutil.which("gio"):
        command = [gio, "trash"]
    else:
        log_debug("Unused sessions kept: no system trash command found")
        return

    for session_id in session_ids:
        try:
            lease = SessionLease(session_id)
        except (OSError, SessionInUseError):
            continue
        try:
            if drafts.has_draft(session_id) or not is_unused_session_directory(project, session_id):
                continue
            subprocess.run(
                [*command, str(project.session_dir(session_id))],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
            log_debug(f"Could not trash unused session {session_id}: {exc}")
        finally:
            lease.close()


async def run_local(
    session_id: str | None = None,
    *,
    model: str | None = None,
    debug: bool = False,
    vanilla: bool = False,
    work_dir: Path | None = None,
    resume_token: str | ResumeToken | None = None,
    resume_executable: str | None = None,
) -> None:
    program_resume: ProgramResumeReporter | None = None

    def _suppress_resume() -> None:
        if program_resume is not None:
            program_resume.suppress_writes()

    with cancel_on_termination(on_terminate=_suppress_resume) as termination:
        program_resume = ProgramResumeReporter.from_terminal(
            token=resume_token,
            executable=resume_executable,
            vanilla=vanilla,
            debug=debug,
            should_suppress=lambda: termination.terminated_by_signal,
        )
        loop = asyncio.get_running_loop()
        previous_sigcont = None
        user_initiated_exit = False
        try:
            if program_resume is not None and hasattr(signal, "SIGCONT"):
                previous = signal.getsignal(signal.SIGCONT)
                if previous in (signal.SIG_DFL, signal.SIG_IGN, None):
                    with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                        loop.add_signal_handler(signal.SIGCONT, program_resume.force_refresh)
                        previous_sigcont = signal.SIG_DFL if previous is None else previous
            user_initiated_exit = await _run_local_ui(
                session_id or uuid4().hex,
                new_session=session_id is None,
                model=model,
                debug=debug,
                vanilla=vanilla,
                work_dir=work_dir,
                program_resume=program_resume,
            )
        finally:
            if previous_sigcont is not None:
                loop.remove_signal_handler(signal.SIGCONT)
                signal.signal(signal.SIGCONT, previous_sigcont)
            if program_resume is not None:
                with contextlib.suppress(Exception):
                    await program_resume.close(clear=user_initiated_exit and not termination.terminated_by_signal)


async def _run_local_ui(
    session_id: str,
    *,
    new_session: bool = False,
    model: str | None = None,
    debug: bool = False,
    vanilla: bool = False,
    work_dir: Path | None = None,
    program_resume: ProgramResumeReporter | None = None,
) -> bool:
    """Run the conversation and return whether the user deliberately exited."""

    new_session_ids = {session_id} if new_session else set()
    update_terminal_title()

    cfg = load_config()
    theme: str | None = cfg.theme
    if theme is None:
        detected = is_light_terminal_background()
        if detected is True:
            theme = "light"
        elif detected is False:
            theme = "dark"
    configure_pt_theme(theme)

    input_provider: PromptToolkitInput | None = None

    def _set_prompt_suggestion(text: str | None) -> None:
        if input_provider is not None:
            input_provider.set_prompt_suggestion(text)

    def _show_transcript_toast(message: str) -> None:
        if input_provider is not None:
            input_provider.show_toast(message)

    def _set_status_lines(
        lines: tuple[PromptStatusLine, ...],
        separator_text: str | None = None,
    ) -> None:
        if input_provider is not None:
            input_provider.set_status_lines(
                lines,
                separator_text=separator_text,
            )

    def _set_stream_lines(
        lines: tuple[str, ...],
        end_of_stream: bool = False,
        style_class: str = CLASS_TOOL_RESULT,
    ) -> None:
        if input_provider is not None:
            input_provider.set_stream_lines(
                lines,
                end_of_stream=end_of_stream,
                style_class=style_class,
            )

    tui_display = TUIDisplay(
        theme=theme,
        on_prompt_suggestion=_set_prompt_suggestion,
        on_status_update=_set_status_lines,
        on_stream_update=_set_stream_lines,
    )

    program_status = ProgramStatusReporter.from_terminal()
    local_turn_ops: set[str] = set()

    # -- interaction pickers (terminal UI, unchanged from the in-process era) --

    def _build_question_items(
        question: user_interaction.AskUserQuestionQuestion,
    ) -> list[SelectItem[str]]:
        import textwrap

        columns = shutil.get_terminal_size((120, 24)).columns
        # 7 = pointer_pad (3) + description indent (4)
        desc_width = max(30, columns - 7)
        items: list[SelectItem[str]] = []
        for idx, option in enumerate(question.options, start=1):
            desc_lines = textwrap.wrap(option.description, width=desc_width, max_lines=5, placeholder=" ...")
            desc_text = "\n".join(f"    {line}" for line in desc_lines) + "\n"
            title: list[tuple[str, str]] = [
                ("class:msg", f"{idx}. {option.label}\n"),
                ("class:meta", desc_text),
            ]
            items.append(
                SelectItem(
                    title=title,
                    value=option.id,
                    search_text=f"{option.label} {option.description}",
                    summary=option.label,
                    markdown=option.markdown,
                )
            )
        return items

    def _build_operation_select_items(
        payload: user_interaction.OperationSelectRequestPayload,
    ) -> list[SelectItem[str]]:
        items: list[SelectItem[str]] = []
        for idx, option in enumerate(payload.options, start=1):
            title: list[tuple[str, str]] = [("class:msg", f"{idx}. {option.label}\n")]
            if option.description:
                title.append(("class:meta", f"    {option.description}\n"))
            items.append(
                SelectItem(
                    title=title,
                    value=option.id,
                    search_text=f"{option.label} {option.description}",
                    summary=option.label,
                )
            )
        return items

    def _pick_model_with_model_picker_style(
        payload: user_interaction.OperationSelectRequestPayload, closed: Event
    ) -> ModelSelectionResult | None:
        if not payload.options:
            return None

        entries = [option.model for option in payload.options if option.model is not None]
        special_opts = [opt for opt in payload.options if opt.model is None]
        leading_items: list[SelectItem[str]] = []
        for opt in special_opts:
            title: list[tuple[str, str]] = [("class:msg", opt.label)]
            if opt.description:
                title.append(("class:meta", f"  {opt.description}"))
            title.append(("class:meta", "\n"))
            leading_items.append(
                SelectItem(
                    title=title,
                    value=opt.id,
                    search_text=f"{opt.label} {opt.description}",
                )
            )

        return select_model_modal(
            models=entries,
            message=payload.question,
            pointer="→",
            initial_selector=payload.initial_value,
            initial_effort=payload.initial_effort,
            initial_speed=payload.initial_speed,
            initial_search_text=payload.initial_search_text,
            query_effort=payload.query_effort,
            model_efforts=payload.model_efforts,
            leading_items=leading_items or None,
            allow_save_default=payload.allow_save_default,
            style=DEFAULT_PICKER_STYLE(),
            closed=closed,
        )

    def _pick_option_with_selector_style(
        payload: user_interaction.OperationSelectRequestPayload, closed: Event
    ) -> str | None:
        selected = select_one(
            message=payload.question,
            items=_build_operation_select_items(payload),
            pointer="→",
            use_search_filter=True,
            initial_search_text=payload.initial_search_text,
            style=DEFAULT_PICKER_STYLE(),
            closed=closed,
        )
        return selected if isinstance(selected, str) else None

    def _submitted_single_choice_response(
        selected_option_id: str,
        model_choice: ModelSelectionResult | None = None,
    ) -> user_interaction.UserInteractionResponse:
        return user_interaction.UserInteractionResponse(
            status="submitted",
            payload=user_interaction.OperationSelectResponsePayload(
                selected_option_id=selected_option_id,
                save_as_default=model_choice.save_as_default if model_choice is not None else None,
                model_efforts=model_choice.model_efforts if model_choice is not None else None,
            ),
        )

    async def _pause_repl_for_external_input() -> Callable[[], None]:
        if input_provider is not None:
            return await input_provider.pause_for_external_input()
        return lambda: None

    async def _collect_interaction_response(
        request_event: events.UserInteractionRequestEvent,
        closed: Event,
    ) -> user_interaction.UserInteractionResponse:
        payload = request_event.payload
        if isinstance(payload, user_interaction.OperationSelectRequestPayload):
            resume_repl = await _pause_repl_for_external_input()
            restore_progress_ui = _agent_busy()
            tui_display.hide_progress_ui()

            model_choice = None
            try:
                if request_event.source == "operation_model":
                    model_choice = await collect_modal(
                        lambda: _pick_model_with_model_picker_style(payload, closed), closed, return_to_prompt=True
                    )
                    selected_id = model_choice.selector if model_choice is not None else None
                else:
                    selected_id = await collect_modal(
                        lambda: _pick_option_with_selector_style(payload, closed), closed, return_to_prompt=True
                    )
            finally:
                resume_repl()
                if restore_progress_ui:
                    tui_display.show_progress_ui()

            if selected_id is None:
                return user_interaction.UserInteractionResponse(status="cancelled", payload=None)
            return _submitted_single_choice_response(selected_id, model_choice)

        if not isinstance(payload, user_interaction.AskUserQuestionRequestPayload):
            return user_interaction.UserInteractionResponse(status="cancelled", payload=None)

        answers: list[user_interaction.AskUserQuestionAnswer] = []
        if request_event.source == "tool":
            tui_display.notify_ask_user_question(
                question_count=len(payload.questions),
                headers=[q.header for q in payload.questions],
            )
        resume_repl = await _pause_repl_for_external_input()
        tui_display.hide_progress_ui(flush_open_blocks=False)

        prompts: list[QuestionPrompt[str]] = []
        for question in payload.questions:
            prompts.append(
                QuestionPrompt(
                    header=question.header,
                    message=question.question,
                    items=_build_question_items(question),
                    multi_select=question.multi_select,
                    input_placeholder=question.input_placeholder or "Type something.",
                    other_value="__other__",
                )
            )

        try:
            selections = await collect_modal(
                lambda: select_questions(
                    questions=prompts,
                    pointer="→",
                    style=DEFAULT_PICKER_STYLE(),
                    closed=closed,
                ),
                closed,
                return_to_prompt=True,
            )
        finally:
            resume_repl()
            tui_display.show_progress_ui()

        if selections is None:
            return user_interaction.UserInteractionResponse(status="cancelled", payload=None)

        for question, selection in zip(payload.questions, selections, strict=False):
            note_text = selection.input_text.strip()
            selected_ids = list(selection.selected_values)
            if note_text:
                if question.multi_select:
                    if "__other__" not in selected_ids:
                        selected_ids.append("__other__")
                else:
                    selected_ids = ["__other__"]
            other_text = note_text if "__other__" in selected_ids and note_text else None
            selected_markdown = None
            if not question.multi_select:
                option_by_id = {option.id: option for option in question.options}
                for option_id in selected_ids:
                    option = option_by_id.get(option_id)
                    if option is not None and (option.markdown or "").strip():
                        selected_markdown = option.markdown
                        break

            annotation = None
            if selected_markdown:
                annotation = user_interaction.AskUserQuestionAnswer.Annotation(
                    markdown=selected_markdown,
                )

            answers.append(
                user_interaction.AskUserQuestionAnswer(
                    question_id=question.id,
                    selected_option_ids=selected_ids,
                    other_text=other_text,
                    note=note_text or None,
                    annotation=annotation,
                )
            )

        return user_interaction.UserInteractionResponse(
            status="submitted",
            payload=user_interaction.AskUserQuestionResponsePayload(answers=answers),
        )

    # -- client wiring --

    model_footer: tuple[str | None, ...] | None = None

    def _on_session_info(info: SessionInfoSnapshot) -> None:
        nonlocal model_footer
        if program_status is not None and info.is_replay_snapshot:
            program_status.report_session_state(info.session_id, info.status, snapshot=True)
        if program_resume is not None and info.work_dir:
            program_resume.report_session(
                session_id=info.session_id,
                work_dir=info.work_dir,
                has_user_messages=info.has_user_messages,
            )
        if info.work_dir:
            # Completers, drag-drop conversion, and path shortening key off
            # the session's directory, which differs from the process CWD
            # when restoring a session rooted elsewhere.
            set_active_work_dir(Path(info.work_dir))
        # The stored selector is not always what runs (a session model can fall
        # back to the main model); a restored session may carry only the selector.
        model_name = info.active_model_name or info.model_config_name
        if model_name:
            tui_display.set_model_name(model_name)
        if input_provider is not None:
            input_provider.set_pending_messages(info.steering)
            input_provider.set_pending_follow_ups(info.follow_ups)
            input_provider.set_startup_loading_title(info.title)
            footer = (model_name, info.model_label, info.provider_name, info.provider_label, info.effort, info.speed)
            if footer != model_footer:
                model_footer = footer
                input_provider.refresh_model_footer()

    def _report_program_status(envelope: events.EventEnvelope) -> None:
        if program_status is None:
            return
        event = envelope.event
        with contextlib.suppress(Exception):
            program_status.report_interaction(event)
            if event.session_id != client.session_id:
                return
            # Buffered initialization statuses must never announce old results.
            if (
                isinstance(event, events.SessionStatusEvent)
                and envelope.event_seq > client.session_info().replay_through_event_seq
            ):
                program_status.report_session_state(event.session_id, event.status)

    async def _on_envelope(envelope: events.EventEnvelope) -> None:
        event = envelope.event
        # Runner-level control event: intercept before the display machine —
        # the summary panel itself replays from ForkSummaryEntry after the
        # switch (see _switch_to_rewounded). Only the client that submitted
        # the op reacts; replayed/stale ready events must not hijack a switch.
        if isinstance(event, events.ForkSummaryReadyEvent):
            if event.operation_id in local_turn_ops:
                # Spawn: _switch_session drains the display queue, which can
                # never settle while this consumer is still inside it.
                _spawn(_switch_to_rewound(event))
            return
        _report_program_status(envelope)
        await _consume_transcript_envelope(tui_display, envelope, _show_transcript_toast)

    client = LocalRuntimeClient(
        session_id,
        on_envelope=_on_envelope,
        on_session_info=_on_session_info,
        on_locate=tui_display.locate_session,
        model=model,
        debug=debug,
        vanilla=vanilla,
        work_dir=work_dir,
    )

    def _agent_busy() -> bool:
        if interrupt_pending and not client.is_running():
            # Our Esc was confirmed (InterruptEvent flipped the mirror). The
            # cancelled turn's OperationFinished trails its wind-down — a
            # slow provider stream close can take seconds — and must not
            # hold the prompt busy or delay the retract prefill.
            return False
        return client.is_running() or bool(local_turn_ops)

    def _session_work_dir() -> Path:
        raw = client.session_info().work_dir
        return Path(raw) if raw else Path.cwd()

    class _AwayRuntimeAdapter:
        def current_session_id(self) -> str | None:
            return client.session_id

        def has_running_tasks(self) -> bool:
            return _agent_busy()

        async def submit(self, operation: op.Operation) -> str:
            return await client.submit(operation)

    away_summary_coordinator = AwaySummaryCoordinator(runtime=_AwayRuntimeAdapter())
    loop = asyncio.get_running_loop()
    prompt_started = asyncio.Event()
    startup_replay_finished = asyncio.Event()
    background_tasks: set[asyncio.Task[None]] = set()

    def _spawn(coro: Coroutine[Any, Any, None]) -> None:
        task = asyncio.create_task(coro)
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    async def _display_idle_bounded(timeout: float = 5.0) -> None:
        # The display-queue join has no natural upper bound. Every await of it
        # sits on a path that holds the input area down (the prompt is erased
        # between inputs); a flooded or stalled renderer must degrade to
        # slightly overlapping output, never to a frozen keyboard.
        try:
            await asyncio.wait_for(client.wait_for_display_idle(), timeout)
        except TimeoutError:
            log_debug("display idle wait timed out; continuing", debug_type=DebugType.EXECUTION)

    # -- local display-control helpers --

    async def _toggle_transcript() -> None:
        await client.emit_local_event(events.ToggleTranscriptDetailEvent(session_id=client.session_id))
        await _display_idle_bounded()
        await settle_flicker_safe_stdout()

    def _request_toggle_transcript() -> None:
        with contextlib.suppress(Exception):
            loop.call_soon_threadsafe(lambda: _spawn(_toggle_transcript()))

    async def _toggle_diffs() -> None:
        await client.emit_local_event(events.ToggleDiffDetailEvent(session_id=client.session_id))
        await _display_idle_bounded()
        await settle_flicker_safe_stdout()

    def _request_toggle_diffs() -> None:
        with contextlib.suppress(Exception):
            loop.call_soon_threadsafe(lambda: _spawn(_toggle_diffs()))

    async def _refresh_transcript() -> None:
        await client.emit_local_event(events.RefreshDisplayEvent(session_id=client.session_id))

    def _request_refresh_transcript() -> None:
        with contextlib.suppress(Exception):
            loop.call_soon_threadsafe(lambda: _spawn(_refresh_transcript()))

    effort_cycle_lock = asyncio.Lock()
    pending_effort_for_session: tuple[str, str | None] | None = None

    async def _change_model_from_prompt(result: ModelSelectionResult) -> None:
        nonlocal pending_effort_for_session
        pending_effort_for_session = None
        await client.submit_and_wait(
            op.ChangeModelOperation(
                session_id=client.session_id,
                model_name=result.selector,
                save_as_default=result.save_as_default,
                model_efforts=result.model_efforts,
            )
        )
        if result.save_as_default and input_provider is not None:
            label = client.session_info().model_label or result.selector
            input_provider.show_toast(f"Saved default: {label}")

    async def _cycle_effort_from_prompt() -> None:
        nonlocal pending_effort_for_session
        info = client.session_info()
        session_id = client.session_id
        # Advance from optimistic pending effort when Shift+Tab is pressed rapidly
        # before the previous ChangeEffortOperation finishes refreshing session_info.
        base_effort = (
            pending_effort_for_session[1]
            if pending_effort_for_session is not None and pending_effort_for_session[0] == session_id
            else info.effort
        )
        target = next_effort(info.supported_efforts, base_effort)
        if target is None:
            if input_provider is not None:
                label = info.model_label or info.active_model_name or info.model_config_name or "Current model"
                input_provider.show_toast(f"{label} does not support switching effort")
            return
        pending_effort_for_session = (session_id, target)
        if input_provider is not None:
            input_provider.show_toast(f"Effort: {target}")
        async with effort_cycle_lock:
            try:
                await client.submit_and_wait(
                    op.ChangeEffortOperation(
                        session_id=session_id,
                        effort=target,
                    )
                )
            finally:
                if pending_effort_for_session == (session_id, target):
                    pending_effort_for_session = None

    async def _get_model_catalog() -> ModelCatalog | None:
        try:
            catalog = await client.get_model_catalog()
        except Exception as exc:
            await client.emit_local_event(
                events.NoticeEvent(
                    session_id=client.session_id,
                    content=f"Could not load models: {exc}",
                    is_error=True,
                )
            )
            return None
        if not catalog.models:
            await _emit_local_notice("No models available.")
            return None
        return catalog

    async def _dequeue_pending_messages() -> tuple[str, ...]:
        # The Runtime-confirmed pop is authoritative. The local mirror can
        # still list a message whose turn the drain already started; filling
        # the buffer from the mirror would resubmit a running message.
        try:
            texts = await client.dequeue_pending_messages()
        except Exception:
            texts = ()
        if input_provider is not None:
            input_provider.set_pending_messages(client.steering_texts())
            input_provider.set_pending_follow_ups(client.follow_up_texts())
        return texts

    def _on_prompt_start() -> None:
        prompt_started.set()
        tui_display.set_progress_ui_suspended(True)
        away_summary_coordinator.notify_prompt_started()

    def _on_prompt_end() -> None:
        away_summary_coordinator.notify_prompt_ended()
        if not _agent_busy():
            tui_display.set_progress_ui_suspended(False)

    def _pre_prompt() -> None:
        if not _agent_busy():
            tui_display.hide_progress_ui()

    # Follow terminal light/dark switches (mode-2031 reports) only when the
    # user did not pin a theme in config. The startup OSC-11 detection above
    # seeds the current value; each report re-themes both UI layers and
    # repaints the transcript from the event tape.
    current_theme = theme

    def _on_terminal_color_scheme_change(new_theme: str) -> None:
        nonlocal current_theme
        if new_theme == current_theme:
            return
        current_theme = new_theme
        configure_pt_theme(new_theme)
        tui_display.set_theme(new_theme)
        _request_refresh_transcript()

    input_provider = PromptToolkitInput(
        pre_prompt=_pre_prompt,
        on_prompt_start=_on_prompt_start,
        on_prompt_end=_on_prompt_end,
        on_user_activity=away_summary_coordinator.notify_user_activity,
        refresh_status=tui_display.refresh_prompt_status,
        get_current_model_config_name=lambda: client.session_info().model_config_name,
        get_active_model_name=lambda: client.session_info().active_model_name,
        get_current_model_provider_name=lambda: client.session_info().provider_name,
        get_current_model_effort=lambda: client.session_info().effort,
        get_current_model_speed=lambda: client.session_info().speed,
        get_model_label=lambda: client.session_info().model_label,
        get_provider_label=lambda: client.session_info().provider_label,
        on_change_model=_change_model_from_prompt,
        on_cycle_effort=_cycle_effort_from_prompt,
        get_model_catalog=_get_model_catalog,
        command_info_provider=get_command_info_list,
        request_toggle_transcript=_request_toggle_transcript,
        request_toggle_diffs=_request_toggle_diffs,
        request_refresh_transcript=_request_refresh_transcript,
        transcript_detail=tui_display._detail,
        on_color_scheme_change=_on_terminal_color_scheme_change if cfg.theme is None else None,
        program_status=program_status,
        exit_as_input=True,
    )
    input_provider.set_dequeue_pending_messages(_dequeue_pending_messages)
    if program_resume is not None:
        program_resume.add_suppress_check(lambda: input_provider.ended_by_tty_eof)
    from klaude_code.tui.task_panel import TaskPanel

    task_panel = TaskPanel(client, input_provider, tui_display.task_attention)

    # -- interrupt handling (Esc / ctrl-c while the agent runs) --

    interrupt_pending = False
    interrupt_target_operation_id: str | None = None

    def _start_interrupt_once() -> None:
        nonlocal interrupt_pending, interrupt_target_operation_id
        if interrupt_pending or not _agent_busy():
            return
        interrupt_pending = True
        interrupt_target_operation_id = client.active_operation_id()
        # Retract only into an empty input box. The prompt layer refuses to
        # overwrite text the user already typed, so the prefill would be
        # dropped and the retracted message lost with no way to recover it.
        typed_text = False
        if input_provider is not None:
            with contextlib.suppress(Exception):
                typed_text = input_provider.has_input_text()
        _spawn(_submit_interrupt(interrupt_target_operation_id, retract=not typed_text))

    async def _submit_interrupt(expected_operation_id: str | None, *, retract: bool) -> None:
        with contextlib.suppress(Exception):
            await client.submit(
                op.InterruptOperation(
                    session_id=client.session_id,
                    expected_operation_id=expected_operation_id,
                    retract_unanswered_input=retract,
                    # Esc mid-queue moves on to the next queued message
                    # (matches normal user input); kill keeps it stopped.
                    resume_follow_ups=True,
                )
            )

    def _request_interrupt_once() -> None:
        with contextlib.suppress(Exception):
            loop.call_soon_threadsafe(_start_interrupt_once)

    # -- watcher: prompt busy state driven by client mirrors --

    async def _watch_state() -> None:
        nonlocal interrupt_pending, interrupt_target_operation_id
        ui_busy = False
        restore_sigint: Callable[[], None] | None = None
        state_changed = client.state_changed_event()
        while True:
            await state_changed.wait()
            state_changed.clear()
            input_provider.set_pending_messages(client.steering_texts())
            input_provider.set_pending_follow_ups(client.follow_up_texts())
            busy = _agent_busy()
            if (
                interrupt_pending
                and busy
                and interrupt_target_operation_id is not None
                and client.active_operation_id() is not None
                and client.active_operation_id() != interrupt_target_operation_id
            ):
                # InterruptEvent and the queue's next TaskStart can arrive
                # before this watcher runs. In that case there is no visible
                # idle edge: the new operation identity is the authoritative
                # boundary, and the old Esc must not keep the prompt latched.
                # A cleared ID can precede idle status; retain its prefill.
                interrupt_pending = False
                interrupt_target_operation_id = None
                local_turn_ops.clear()
                _ = client.consume_interrupt_prefill()
            if busy and not ui_busy:
                ui_busy = True
                input_provider.set_agent_running(True)
                input_provider.set_interrupt_handler(_request_interrupt_once)
                restore_sigint = install_sigint_interrupt(_request_interrupt_once)
                continue
            if not busy and ui_busy:
                # Debounce the idle gap between runtime-drained queue turns.
                if client.steering_texts() and not interrupt_pending:
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(state_changed.wait(), timeout=1.0)
                    if _agent_busy():
                        continue
                if interrupt_pending:
                    # The interrupted ops' formal finishes trail the task
                    # wind-down; they must not re-busy the prompt after this
                    # transition.
                    local_turn_ops.clear()
                ui_busy = False
                input_provider.set_interrupt_handler(None)
                if restore_sigint is not None:
                    with contextlib.suppress(Exception):
                        restore_sigint()
                    restore_sigint = None
                await _display_idle_bounded()
                await settle_flicker_safe_stdout()
                away_summary_coordinator.notify_task_finished()
                interrupt_pending = False
                interrupt_target_operation_id = None
                input_provider.set_pending_messages(client.steering_texts())
                input_provider.set_pending_follow_ups(client.follow_up_texts())
                # Clear the running flag BEFORE applying the prefill:
                # set_next_prefill only restarts the prompt when the agent is
                # idle — applied the other way round, the retracted text sat
                # in _next_prefill_text and resurfaced after the NEXT turn.
                input_provider.set_agent_running(False)
                prefill = client.consume_interrupt_prefill()
                if prefill is not None:
                    input_provider.set_next_prefill(prefill)
                continue
            if not busy and not ui_busy:
                # A retract event can trail the idle transition (e.g. the
                # Runtime flushed the interrupt batch, then stalled before the
                # retraction). Apply a late prefill instead of shelving it
                # until some future prompt rebuild.
                prefill = client.consume_interrupt_prefill()
                if prefill is not None:
                    input_provider.set_next_prefill(prefill)

    # -- interaction consumer --

    async def _consume_interactions() -> None:
        queue = client.interaction_requests()
        while True:
            request_event = await queue.get()
            closed = client.interaction_closed_event(request_event)
            # Replay may contain both a request and its later resolution. Only
            # open a modal after the initial replay has fully settled.
            await startup_replay_finished.wait()
            if closed.is_set():
                continue
            task_panel.close()
            try:
                response = await _collect_interaction_response(request_event, closed)
            except asyncio.CancelledError:
                raise
            except Exception:
                response = user_interaction.UserInteractionResponse(status="cancelled", payload=None)
            if closed.is_set():
                continue
            with contextlib.suppress(Exception):
                await client.submit(
                    op.UserInteractionRespondOperation(
                        session_id=request_event.session_id,
                        request_id=request_event.request_id,
                        response=response,
                    )
                )

    # -- startup: replay after the first prompt paint --

    async def _startup_replay() -> None:
        await prompt_started.wait()
        input_provider.set_startup_loading(True)
        try:
            client.start_display()
            try:
                await asyncio.wait_for(client.wait_for_replay_complete(), timeout=15.0)
            except TimeoutError:
                await _emit_local_notice("History replay did not complete.")
            await _display_idle_bounded()
        finally:
            input_provider.set_startup_loading(False)
            startup_replay_finished.set()

    # -- submission helpers --

    async def _emit_local_notice(text: str) -> None:
        await client.emit_local_event(events.NoticeEvent(session_id=client.session_id, content=text))

    def _track_foreground_op(operation_id: str) -> None:
        local_turn_ops.add(operation_id)
        client.state_changed_event().set()

        async def _await_done() -> None:
            # CancelledError is not Exception: a cancelled op future (e.g. a
            # sibling waiter timing out) must still release the busy state.
            try:
                await client.wait_for(operation_id)
            finally:
                local_turn_ops.discard(operation_id)
                client.state_changed_event().set()

        _spawn(_await_done())

    async def _submit_turn(run_op: op.RunAgentOperation) -> None:
        await client.submit(run_op)
        _track_foreground_op(run_op.id)

    def _queue_input(payloads: list[UserInputPayload]) -> None:
        # Optimistic: mirror + queue UI update now; the Runtime's queue
        # event reconciles. Awaiting the round trip in
        # the input loop kept the prompt — and the whole bottom bar — torn
        # down until the Runtime replied: a visible blink on every queued
        # submission.
        follow_up = payloads[0].delivery == "follow_up"
        if follow_up:
            client.optimistically_append_follow_ups([p.text for p in payloads])
        else:
            client.optimistically_append_steering([p.text for p in payloads])
        input_provider.set_pending_messages(client.steering_texts())
        input_provider.set_pending_follow_ups(client.follow_up_texts())

        async def _submit_queued() -> None:
            for payload in payloads:
                try:
                    operation = (
                        op.QueueFollowUpOperation(session_id=client.session_id, input=payload)
                        if follow_up
                        else op.SteerAgentOperation(session_id=client.session_id, input=payload)
                    )
                    await client.submit_and_wait(operation)
                except Exception:
                    # A swallowed failure left the mirror showing a message
                    # the Runtime never accepted: the queue looked pending
                    # forever and the text was silently lost. Roll back and
                    # hand the text back to the user instead.
                    if follow_up:
                        client.remove_optimistic_follow_up(payload.text)
                    else:
                        client.remove_optimistic_steering(payload.text)
                    input_provider.set_pending_messages(client.steering_texts())
                    input_provider.set_pending_follow_ups(client.follow_up_texts())
                    preview = payload.text if len(payload.text) <= 120 else payload.text[:119] + "…"
                    with contextlib.suppress(Exception):
                        await _emit_local_notice(f"Message could not be queued: {preview}")

        _spawn(_submit_queued())

    async def _switch_session(new_session_id: str) -> None:
        await _display_idle_bounded()
        await client.switch_session(new_session_id)
        input_provider.set_active_session(client.session_id)
        client.start_display()
        try:
            await asyncio.wait_for(client.wait_for_replay_complete(), timeout=15.0)
        except TimeoutError:
            await _emit_local_notice("History replay did not complete.")

    async def _switch_to_forked(operation: op.ForkAndSwitchSessionOperation, notice: str | None = None) -> None:
        await _switch_session(operation.new_session_id)
        await client.emit_local_event(
            events.NoticeEvent(
                session_id=operation.new_session_id,
                content=notice
                or f"Forked session active. To switch back: `klaude -r {operation.original_session_short_id}`",
                style="fork.notice",
            )
        )

    async def _switch_to_rewound(event: events.ForkSummaryReadyEvent) -> None:
        # The rewind op normally finishes right after ForkSummaryReadyEvent
        # (the handler returns immediately after emitting it). Drain the op's
        # completion so local_turn_ops busy-tracking ends cleanly, then switch.
        # Bounded: a lost OperationFinished must not strand the client on the
        # old session.
        busy_token = f"rewind-switch-{event.operation_id}"
        local_turn_ops.add(busy_token)
        client.state_changed_event().set()
        try:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(client.wait_for(event.operation_id), timeout=10.0)
            await _switch_to_forked(
                op.ForkAndSwitchSessionOperation(
                    session_id=event.session_id,
                    new_session_id=event.new_session_id,
                    original_session_short_id=event.original_session_short_id,
                ),
                notice=f"Rewound session active. To switch back: `klaude -r {event.original_session_short_id}`",
            )
        finally:
            local_turn_ops.discard(busy_token)
            client.state_changed_event().set()

    async def _handle_command_result(result: CommandResult) -> None:
        if result.toast is not None:
            input_provider.show_toast(result.toast)
        for evt in result.events or []:
            await client.emit_local_event(evt)
        for operation in result.operations or []:
            if isinstance(operation, op.ClearSessionOperation):
                new_id = await client.create_session()
                new_session_ids.add(new_id)
                await _switch_session(new_id)
                continue
            if isinstance(operation, op.ForkAndSwitchSessionOperation):
                await _switch_to_forked(operation)
                continue
            if isinstance(operation, op.RunAgentOperation):
                await _submit_turn(operation)
                continue
            await client.submit(operation)
            _track_foreground_op(operation.id)

    def _load_command_agent(raw_text: str) -> CommandAgent:
        del raw_text
        return client.command_agent()

    async def _dispatch_background_command(user_input: UserInputPayload) -> None:
        try:
            agent = await asyncio.to_thread(_load_command_agent, user_input.text)
            result = await dispatch_command(user_input, agent, submission_id=uuid4().hex)
        except Exception as exc:
            await _emit_local_notice(f"Command failed: {exc}")
            return
        if result.open_task_panel:
            _spawn(task_panel.open())
            return
        for evt in result.events or []:
            await client.emit_local_event(evt)
        for operation in result.operations or []:
            await client.submit(operation)

    async def _submit_idle_input(user_input: UserInputPayload) -> None:
        """Dispatch one input while the session is idle."""
        text = user_input.text
        if text.startswith("！"):
            text = "!" + text[1:]
            user_input = UserInputPayload(text=text, images=user_input.images)

        with diagnostic_phase("input.publish", client.session_id):
            await client.emit_user_message(
                events.UserMessageEvent(content=user_input.text, session_id=client.session_id, images=user_input.images)
            )

        if text.startswith("!"):
            command = text[1:].lstrip(" \t")
            if command == "":
                return
            bash_op = op.RunBashOperation(session_id=client.session_id, command=command)
            await client.submit(bash_op)
            _track_foreground_op(bash_op.id)
            return

        if text.lstrip().startswith("/"):
            run_in_foreground = has_standalone_command(text)
            try:
                agent = await asyncio.to_thread(_load_command_agent, text)
                result = await dispatch_command(
                    user_input, agent, submission_id=uuid4().hex, select_inline=input_provider.choose_inline_option
                )
            except Exception as exc:
                await _emit_local_notice(f"Command failed: {exc}")
                return
            if run_in_foreground:
                # Interactive commands own the terminal; keep the prompt idle
                # and process their operations inline.
                for evt in result.events or []:
                    await client.emit_local_event(evt)
                for operation in result.operations or []:
                    try:
                        # The op keeps running in-process after a timeout;
                        # only the inline wait is bounded — a frozen Runtime
                        # must not hold the input area down indefinitely.
                        await asyncio.wait_for(client.submit_and_wait(operation), timeout=30.0)
                    except TimeoutError:
                        await _emit_local_notice("The command is taking long; it continues in this process.")
                await _display_idle_bounded()
                await settle_flicker_safe_stdout()
                return
            await _handle_command_result(result)
            await _display_idle_bounded()
            return

        with diagnostic_phase("input.submit", client.session_id):
            await _submit_turn(op.RunAgentOperation(session_id=client.session_id, input=user_input))

    # -- main --

    watcher_task: asyncio.Task[None] | None = None
    interaction_task: asyncio.Task[None] | None = None
    startup_task: asyncio.Task[None] | None = None
    exited_via_ctrl_c = False
    user_initiated_exit = False

    try:
        await tui_display.start()
        await client.start()
        input_provider.set_active_session(client.session_id)
        await away_summary_coordinator.start()

        watcher_task = asyncio.create_task(_watch_state())
        interaction_task = asyncio.create_task(_consume_interactions())
        startup_task = asyncio.create_task(_startup_replay())

        # Seed prompt state after local initialization.
        client.state_changed_event().set()

        await input_provider.start()
        inputs_iter = cast("AsyncGenerator[UserInputPayload]", input_provider.iter_inputs())
        async with contextlib.aclosing(inputs_iter) as inputs:
            async for user_input in inputs:
                if is_exit_input(user_input.text):
                    if client.has_running_tasks():
                        closed = Event()
                        try:
                            selected = await collect_modal(
                                lambda closed=closed: select_one(
                                    message="Stop running tasks, save this session, and exit?",
                                    items=[
                                        SelectItem[bool](
                                            title=[("class:msg", "Keep working\n")], value=False, search_text="keep"
                                        ),
                                        SelectItem[bool](
                                            title=[("class:msg", "Stop tasks and exit\n")],
                                            value=True,
                                            search_text="stop",
                                        ),
                                    ],
                                    use_search_filter=False,
                                    initial_value=False,
                                    style=DEFAULT_PICKER_STYLE(),
                                    closed=closed,
                                ),
                                closed,
                                return_to_prompt=True,
                            )
                        except EOFError:
                            if program_resume is not None:
                                program_resume.suppress_writes()
                            break
                        if selected is not True:
                            continue
                    user_initiated_exit = True
                    break
                if user_input.text.strip() == "":
                    continue
                if command_switches_session(user_input.text) and client.has_running_tasks():
                    await _emit_local_notice("Stop running tasks with /stop before switching sessions.")
                    continue
                try:
                    if has_background_command(user_input.text):
                        await _dispatch_background_command(user_input)
                        continue

                    if interrupt_pending and _agent_busy():
                        # Esc-then-type: wait for the interrupted turn to wind
                        # down, then start a fresh turn with this input.
                        deadline = loop.time() + 10.0
                        state_changed = client.state_changed_event()
                        while _agent_busy() and loop.time() < deadline:
                            with contextlib.suppress(TimeoutError):
                                await asyncio.wait_for(state_changed.wait(), timeout=0.25)
                            state_changed.clear()

                    if _agent_busy():
                        if requires_client_dispatch(user_input.text):
                            await _emit_local_notice("This command cannot be queued; press esc to interrupt first.")
                            continue
                        _queue_input(list(_split_queue_edit_payload(user_input)))
                        continue

                    payloads = _split_queue_edit_payload(user_input)
                    first, rest = payloads[0], payloads[1:]
                    await _submit_idle_input(first)
                    if rest:
                        _queue_input(rest)
                except (ValueError, RuntimeError) as exc:
                    await _emit_local_notice(f"Command failed: {exc}")

    except KeyboardInterrupt:
        exited_via_ctrl_c = True
        user_initiated_exit = True
    finally:
        if program_resume is not None and input_provider.ended_by_tty_eof:
            program_resume.suppress_writes()
        tui_display.set_progress_ui_suspended(False)
        for task in (watcher_task, interaction_task, startup_task):
            if task is not None and not task.done():
                task.cancel()
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await task
        for task in list(background_tasks):
            if not task.done():
                task.cancel()
        if background_tasks:
            await asyncio.gather(*background_tasks, return_exceptions=True)

        with contextlib.suppress(Exception):
            await away_summary_coordinator.stop()

        if program_status is not None:
            with contextlib.suppress(Exception):
                await program_status.close()
        input_stopped = False
        with contextlib.suppress(Exception):
            await input_provider.stop()
            input_stopped = True
        try:
            await client.close()
        except Exception as exc:
            log((f"Session cleanup failed: {exc}", "red"))
        else:
            if new_session_ids and input_stopped and user_initiated_exit and not input_provider.ended_by_tty_eof:
                await asyncio.to_thread(_trash_unused_sessions, new_session_ids, work_dir or _session_work_dir())
        with contextlib.suppress(Exception):
            await tui_display.stop()
        with contextlib.suppress(Exception):
            stream = getattr(sys, "__stdout__", None) or sys.stdout
            stream.write("\033[?25h")
            stream.flush()

        work_dir = _session_work_dir()
        # log_console has no theme of its own, so lend it the palette the
        # session was drawn with before printing the farewell in grey.
        with contextlib.suppress(Exception):
            log_console.push_theme(get_theme(current_theme).app_theme)
        info = ThemeKey.METADATA.value
        if exited_via_ctrl_c:
            log(("Bye!", info))
        if Session.exists(client.session_id, work_dir=work_dir):
            short_id = Session.shortest_unique_prefix(client.session_id, work_dir=work_dir)
            if Session.has_user_messages(client.session_id, work_dir=work_dir):
                log((f"Session ID: {client.session_id}", info))
                log((f"Resume with: klaude -r {short_id}", info))

    return user_initiated_exit and not input_provider.ended_by_tty_eof
