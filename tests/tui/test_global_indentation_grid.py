"""Regression tests for the global 2-column TUI indentation and gutter grid."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import patch

from prompt_toolkit.completion import Completion
from prompt_toolkit.formatted_text import StyleAndTextTuples
from rich.cells import cell_len
from rich.console import Console, RenderableType
from rich.text import Text

from klaude_code.protocol import events
from klaude_code.protocol.llm_param import LLMClientProtocol, LLMConfigParameter
from klaude_code.protocol.message import DeveloperMessage
from klaude_code.protocol.models import (
    DeveloperUIExtra,
    SkillListingUIItem,
    SubAgentState,
)
from klaude_code.protocol.models.session_status import SessionStatus
from klaude_code.tui.commands import (
    AppendAssistant,
    AppendThinking,
    EndAssistantStream,
    EndThinkingStream,
    PromptStatusLine,
    SpinnerStatusLine,
    StartAssistantStream,
    StartThinkingStream,
    SubAgentSummary,
)
from klaude_code.tui.components.away_summary import render_away_summary
from klaude_code.tui.components.developer import render_developer_message
from klaude_code.tui.components.errors import render_error
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.components.tools import (
    MARK_BASH,
    MARK_READ,
    TOOL_GROUP_INDENT,
    TOOL_RESULT_INDENT,
    TOOL_SUBJECT_INDENT,
    AdaptiveIndent,
)
from klaude_code.tui.components.tools._common import render_tool_call_tree
from klaude_code.tui.components.user_input import USER_MESSAGE_MARK, render_interrupt, render_user_input
from klaude_code.tui.components.welcome import render_welcome
from klaude_code.tui.input.completion_menu import build_completion_panel_fragments
from klaude_code.tui.input.prompt_status_bar import PromptBottomBar
from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput
from klaude_code.tui.layout import (
    GUTTER_WIDTH,
    INDENT_STEP,
    L0_CONTENT_INDENT,
    L1_CONTENT_INDENT,
    L1_MARK_INDENT,
    L2_MARK_INDENT,
    STATUS_SPINNER_FRAMES,
)
from klaude_code.tui.machine import DisplayStateMachine
from klaude_code.tui.renderer import THINKING_LIVE_TAIL_LEFT_PADDING, TUICommandRenderer
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail


def _cell_column(line: str, needle: str) -> int:
    index = line.index(needle)
    return cell_len(line[:index])


def _render_plain_lines(renderable: RenderableType, *, width: int = 100) -> list[str]:
    console = Console(width=width, record=True, theme=get_theme().app_theme)
    console.print(renderable)
    return [line.rstrip() for line in console.export_text(styles=False).splitlines() if line.strip()]


def _fragments_to_text(fragments: StyleAndTextTuples) -> str:
    return "".join(text for _style, text, *_ in fragments)


def test_layout_grid_constants_and_glyph_widths() -> None:
    assert GUTTER_WIDTH == 2
    assert INDENT_STEP == 2
    assert L0_CONTENT_INDENT == 2
    assert L1_MARK_INDENT == 2
    assert L1_CONTENT_INDENT == 4
    assert L2_MARK_INDENT == 4
    assert TOOL_GROUP_INDENT == L1_MARK_INDENT == 2
    assert TOOL_RESULT_INDENT == L1_CONTENT_INDENT == 4
    assert TOOL_SUBJECT_INDENT == 12
    assert THINKING_LIVE_TAIL_LEFT_PADDING == L0_CONTENT_INDENT == 2
    assert cell_len(USER_MESSAGE_MARK) == GUTTER_WIDTH
    assert len(STATUS_SPINNER_FRAMES) == 8
    assert all(cell_len(frame) == 1 for frame in STATUS_SPINNER_FRAMES)
    # 4x2 (8-dot) Braille frames cover the bottom row (dots 7 and 8: bits 0x40 and 0x80).
    assert any((ord(frame) - 0x2800) & 0x40 for frame in STATUS_SPINNER_FRAMES)
    assert any((ord(frame) - 0x2800) & 0x80 for frame in STATUS_SPINNER_FRAMES)


def test_scrollback_l0_components_align_mark_at_col_0_and_body_at_col_2() -> None:
    welcome_lines = _render_plain_lines(
        render_welcome(
            events.WelcomeEvent(
                session_id="main",
                work_dir="/tmp",
                llm_config=LLMConfigParameter(
                    protocol=LLMClientProtocol.OPENAI,
                    model_id="test-model",
                    provider_name="test-provider",
                ),
            ),
            detail=Detail.COMPACT,
        )
    )
    assert _cell_column(welcome_lines[0], "▌") == 0
    assert _cell_column(welcome_lines[0], "Klaude Code") == L0_CONTENT_INDENT

    user_lines = _render_plain_lines(render_user_input("hello\nsecond line"))
    assert _cell_column(user_lines[0], "❯") == 0
    assert _cell_column(user_lines[0], "hello") == L0_CONTENT_INDENT
    assert _cell_column(user_lines[1], "second line") == L0_CONTENT_INDENT

    fatal_lines = _render_plain_lines(render_error(Text("Fatal failure")))
    assert _cell_column(fatal_lines[0], "✘") == 0
    assert _cell_column(fatal_lines[0], "Fatal failure") == L0_CONTENT_INDENT

    interrupt_lines = _render_plain_lines(render_interrupt())
    assert _cell_column(interrupt_lines[0], "●") == 0
    assert _cell_column(interrupt_lines[0], "Interrupted by user") == L0_CONTENT_INDENT

    recap_lines = _render_plain_lines(render_away_summary(events.AwaySummaryEvent(session_id="main", text="Back soon")))
    assert _cell_column(recap_lines[0], "※") == 0
    assert _cell_column(recap_lines[0], "Recap") == L0_CONTENT_INDENT

    renderer = TUICommandRenderer(detail=TranscriptDetail(Detail.FULL))
    output = io.StringIO()
    console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    console.push_theme(renderer.themes.markdown_theme)
    renderer.console = console

    renderer.display_time_marker("19:10")
    asyncio.run(
        renderer.execute(
            [
                StartThinkingStream(session_id="main"),
                AppendThinking(session_id="main", content="Thinking prose"),
                EndThinkingStream(session_id="main"),
                StartAssistantStream(session_id="main"),
                AppendAssistant(session_id="main", content="Assistant prose"),
                EndAssistantStream(session_id="main"),
            ]
        )
    )
    rendered = [line.rstrip() for line in output.getvalue().splitlines() if line.strip()]
    time_line = next(line for line in rendered if "19:10" in line)
    thinking_line = next(line for line in rendered if "Thinking prose" in line)
    assistant_line = next(line for line in rendered if "Assistant prose" in line)

    assert _cell_column(time_line, "⏱") == 0
    assert _cell_column(time_line, "19:10") == L0_CONTENT_INDENT
    assert _cell_column(thinking_line, "∵") == 0
    assert _cell_column(thinking_line, "Thinking prose") == L0_CONTENT_INDENT
    assert _cell_column(assistant_line, "●") == 0
    assert _cell_column(assistant_line, "Assistant prose") == L0_CONTENT_INDENT


def test_scrollback_l1_and_l2_components_align_to_cols_2_4_6_and_12() -> None:
    dev_event = events.DeveloperMessageEvent(
        session_id="main",
        item=DeveloperMessage(
            parts=[],
            ui_extra=DeveloperUIExtra(items=[SkillListingUIItem(names=["a", "b"])]),
        ),
    )
    dev_lines = _render_plain_lines(render_developer_message(dev_event))
    assert _cell_column(dev_lines[0], "+") == L1_MARK_INDENT
    assert _cell_column(dev_lines[0], "2 available skills") == L1_CONTENT_INDENT

    retry_lines = _render_plain_lines(AdaptiveIndent(render_error(Text("Retrying"), can_retry=True), TOOL_GROUP_INDENT))
    assert _cell_column(retry_lines[0], "✘") == L1_MARK_INDENT
    assert _cell_column(retry_lines[0], "Retrying") == L1_CONTENT_INDENT

    bash_lines = _render_plain_lines(render_tool_call_tree(mark=MARK_BASH, tool_name="Bash", details=Text("pytest -q")))
    read_lines = _render_plain_lines(render_tool_call_tree(mark=MARK_READ, tool_name="Read", details=Text("app.py")))
    for lines, mark, name, arg in (
        (bash_lines, MARK_BASH, "Bash", "pytest -q"),
        (read_lines, MARK_READ, "Read", "app.py"),
    ):
        assert _cell_column(lines[0], mark) == L1_MARK_INDENT
        assert _cell_column(lines[0], name) == L1_CONTENT_INDENT
        assert _cell_column(lines[0], arg) == TOOL_SUBJECT_INDENT

    subject_out_lines = _render_plain_lines(AdaptiveIndent(Text("4322 passed"), TOOL_SUBJECT_INDENT))
    assert _cell_column(subject_out_lines[0], "4322 passed") == TOOL_SUBJECT_INDENT

    panel_out_lines = _render_plain_lines(AdaptiveIndent(Text("block result"), TOOL_RESULT_INDENT))
    assert _cell_column(panel_out_lines[0], "block result") == L1_CONTENT_INDENT

    renderer = TUICommandRenderer(detail=TranscriptDetail(Detail.COMPACT))
    output = io.StringIO()
    console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    console.push_theme(renderer.themes.markdown_theme)
    renderer.console = console
    renderer.register_session(
        "child-1",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="scan layout", sub_agent_prompt=""),
    )
    renderer.display_sub_agent_batch_summary(
        (
            SubAgentSummary(
                session_id="child-1",
                title="Finder",
                description="scan layout",
                status="success",
                model_id="test-model",
                duration_s=2.0,
                tool_count=1,
                token_count=100,
                result_summary="Aligned cleanly",
            ),
        )
    )
    sub_lines = [line.rstrip() for line in output.getvalue().splitlines() if line.strip()]
    assert _cell_column(sub_lines[0], "▌") == 0
    assert _cell_column(sub_lines[0], "Finder") == L0_CONTENT_INDENT
    assert _cell_column(sub_lines[1], "▌") == 0
    assert _cell_column(sub_lines[1], "↳") == L0_CONTENT_INDENT
    assert _cell_column(sub_lines[1], "Aligned cleanly") == L1_CONTENT_INDENT


def test_status_bar_thinking_tail_queue_and_prompt_align_globally() -> None:
    stream_updates: list[tuple[str, ...]] = []
    status_updates: list[tuple[PromptStatusLine, ...]] = []

    renderer = TUICommandRenderer(
        detail=TranscriptDetail(Detail.COMPACT),
        status_sink=lambda lines, _sep: status_updates.append(lines),
        stream_sink=lambda lines, _end, _cls="": stream_updates.append(lines),
    )
    output = io.StringIO()
    console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    console.push_theme(renderer.themes.markdown_theme)
    renderer.console = console
    renderer.set_progress_ui_suspended(True)

    # Compact thinking live tail aligns to Col 2.
    asyncio.run(
        renderer.execute(
            [
                StartThinkingStream(session_id="main"),
                AppendThinking(session_id="main", content="Inspecting layout grid"),
            ]
        )
    )
    assert stream_updates
    assert _cell_column(stream_updates[-1][0], "Inspecting layout grid") == L0_CONTENT_INDENT

    # Main status, animated/static sub-agent rows, continuation rows, and task footer.
    renderer.register_session(
        "child-run",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="running", sub_agent_prompt=""),
    )
    renderer.register_session(
        "child-done",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="done", sub_agent_prompt=""),
    )
    machine = DisplayStateMachine()
    machine._primary_session_id = "main"
    machine._session_statuses["main"] = SessionStatus.model_validate({"owned": {"active_agents": 1}})
    footer_text = machine._main_task_status()
    assert footer_text is not None
    renderer._main_task_status = footer_text

    renderer.spinner_start()
    renderer.spinner_update(
        status_lines=(
            SpinnerStatusLine(text=Text("Thinking…")),
            SpinnerStatusLine(text=Text("Finder: running"), session_id="child-run", sub_agent_animated=True),
            SpinnerStatusLine(text=Text("Read layout.py"), session_id="child-run", sub_agent_continuation=True),
            SpinnerStatusLine(text=Text("Finder: done ✓"), session_id="child-done", sub_agent_animated=False),
        )
    )

    bar = PromptBottomBar(invalidate=lambda: None)
    bar.set_status_lines(status_updates[-1])

    for frame_index, glyph in enumerate(STATUS_SPINNER_FRAMES):
        bar._status_spinner_frame = frame_index
        head_text = _fragments_to_text(bar._get_status_fragments())
        assert _cell_column(head_text, glyph) == 0
        assert _cell_column(head_text, "Thinking…") == L0_CONTENT_INDENT

        tail_lines = _fragments_to_text(bar._get_status_tail_fragments()).splitlines()
        assert _cell_column(tail_lines[0], glyph) == L1_MARK_INDENT
        assert _cell_column(tail_lines[0], "Finder: running") == L1_CONTENT_INDENT
        assert _cell_column(tail_lines[1], "↳") == L2_MARK_INDENT
        assert _cell_column(tail_lines[1], "Read layout.py") == L2_MARK_INDENT + GUTTER_WIDTH
        assert _cell_column(tail_lines[2], "●") == L1_MARK_INDENT
        assert _cell_column(tail_lines[2], "Finder: done") == L1_CONTENT_INDENT
        assert _cell_column(tail_lines[3], "◈") == 0
        assert _cell_column(tail_lines[3], "1 agent running") == L0_CONTENT_INDENT

    # Waiting main status aligns ↳ at Col 0 and text at Col 2.
    bar.set_status_lines((PromptStatusLine("Waiting for Finder…", waiting=True),))
    waiting_text = _fragments_to_text(bar._get_status_fragments())
    assert _cell_column(waiting_text, "↳") == 0
    assert _cell_column(waiting_text, "Waiting for Finder…") == L0_CONTENT_INDENT

    # Queue header aligns at Col 2; divider and items align at Col 4.
    bar.set_pending_messages(("steer first",))
    bar.set_pending_follow_ups(("follow second",))
    queue_lines = _fragments_to_text(bar._get_pending_message_fragments()).splitlines()
    assert _cell_column(queue_lines[0], "Queued 2") == L0_CONTENT_INDENT
    assert _cell_column(queue_lines[1], "1.") == L1_CONTENT_INDENT
    assert _cell_column(queue_lines[2], "── task end ──") == L1_CONTENT_INDENT
    assert _cell_column(queue_lines[3], "2.") == L1_CONTENT_INDENT

    # Prompt running placeholder, footer, and completion menu align to Col 2.
    prompt_input = PromptToolkitInput()
    prompt_input.set_agent_running(True)
    placeholder_text = _fragments_to_text(list(prompt_input._build_placeholder()))
    assert _cell_column(f"{USER_MESSAGE_MARK}{placeholder_text}", "Steer the main agent") == L0_CONTENT_INDENT

    prompt_input.set_status_lines((PromptStatusLine("in 10 · out 5", kind="metadata"),))
    fake_output = SimpleNamespace(get_size=lambda: SimpleNamespace(columns=120, rows=40))
    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=SimpleNamespace(output=fake_output)):
        footer_lines = _fragments_to_text(prompt_input._get_input_footer_fragments()).splitlines()
    assert len(footer_lines[0]) - len(footer_lines[0].lstrip(" ")) == L0_CONTENT_INDENT
    assert _cell_column(footer_lines[1], "in 10 · out 5") == L0_CONTENT_INDENT

    completion_lines = _fragments_to_text(
        build_completion_panel_fragments(
            [Completion("help", display="/help"), Completion("model", display="/model")],
            selected_index=0,
            width=80,
            max_height=5,
        )
    ).splitlines()
    assert _cell_column(completion_lines[0], "→") == 0
    assert _cell_column(completion_lines[0], "/help") == L0_CONTENT_INDENT
    assert _cell_column(completion_lines[1], "/model") == L0_CONTENT_INDENT
