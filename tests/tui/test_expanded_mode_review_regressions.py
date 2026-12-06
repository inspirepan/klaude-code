"""Regression tests for independent code review findings on expanded-mode TUI polish."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import asyncio
import io
import json
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from prompt_toolkit.formatted_text import fragment_list_to_text
from rich.console import Console

from klaude_code.protocol import events, tools
from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference, TaskRequest, TaskResponse
from klaude_code.protocol.models import (
    DiffFileDiff,
    DiffLine,
    DiffSpan,
    DiffUIExtra,
    ReadPreviewLine,
    ReadPreviewUIExtra,
    SubAgentState,
)
from klaude_code.tui import workspace
from klaude_code.tui.client.base import SessionInfoSnapshot
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.components.tools._common import render_generic_tool_call
from klaude_code.tui.components.tools._dispatch import render_tool_result
from klaude_code.tui.components.tools._read import render_full_read_result
from klaude_code.tui.display import TUIDisplay
from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput
from klaude_code.tui.machine import DisplayStateMachine
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail
from tests.tui.test_transcript_toggle import make_envelope, patch_scrollback_writes


def _render_text(renderable: object, *, width: int = 100, tty: bool = False) -> str:
    buf = io.StringIO()
    console = Console(
        file=buf,
        width=width,
        force_terminal=tty,
        color_system="truecolor" if tty else None,
        theme=get_theme().app_theme,
    )
    console.print(renderable, end="")
    return buf.getvalue()


@pytest.mark.parametrize("width", [40, 60])
def test_narrow_running_footer_preserves_model_and_running_hint_with_mode_and_toast(width: int) -> None:
    detail = TranscriptDetail(Detail.COMPACT)
    prompt = PromptToolkitInput(
        get_session_info=lambda: SessionInfoSnapshot(active_model_name="gpt-6.2-sol", provider_name="chatgpt"),
        transcript_detail=detail,
    )
    prompt.set_agent_running(True)
    prompt._bottom_bar._running_separator_label = "12s · esc to interrupt"
    fake_app = SimpleNamespace(output=SimpleNamespace(get_size=lambda: SimpleNamespace(rows=24, columns=width)))

    with patch("klaude_code.tui.input.prompt_toolkit.get_app", return_value=fake_app):
        base_height = prompt._get_input_footer_height()

        # Expanded mode keeps model + running clock/esc alongside expanded indicator.
        detail.set(Detail.FULL)
        expanded_line = fragment_list_to_text(prompt._get_input_footer_fragments()).splitlines()[0]
        assert prompt._get_input_footer_height() == base_height
        assert "gpt-6.2-sol" in expanded_line
        assert "12s" in expanded_line and "esc" in expanded_line
        assert "expanded" in expanded_line

        # Compact diffs-expanded mode also preserves model + running hint.
        detail.set(Detail.COMPACT)
        detail.diffs_expanded = True
        diffs_line = fragment_list_to_text(prompt._get_input_footer_fragments()).splitlines()[0]
        assert prompt._get_input_footer_height() == base_height
        assert "gpt-6.2-sol" in diffs_line
        assert "12s" in diffs_line and "esc" in diffs_line
        assert "diffs" in diffs_line

        # Toast while running preserves model + running hint without changing height.
        prompt.show_toast("Diffs & summaries expanded", duration_s=2.0)
        toast_line = fragment_list_to_text(prompt._get_input_footer_fragments()).splitlines()[0]
        assert prompt._get_input_footer_height() == base_height
        assert "gpt-6.2-sol" in toast_line
        assert "12s" in toast_line and "esc" in toast_line
        assert "Diffs" in toast_line


def test_replay_preserves_order_with_same_session_task_result_and_time_marker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def run() -> None:
        writes = patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        display._detail.set(Detail.FULL)
        try:
            t0 = 1_700_000_000.0
            child_state = SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="scan",
                sub_agent_prompt="check",
            )
            task_entry = BackgroundTaskSnapshot(
                ref=TaskReference(kind="shell", owner_session_id="main", task_id="shell-1", run_id="run-1"),
                description="pytest run",
                status="running",
                started_at=t0,
                delivery_id="task-result:shell-1",
            )
            task_result = events.TaskControlResultEvent(
                session_id="main",
                timestamp=t0 + 2.0,
                request=TaskRequest(action="list"),
                response=TaskResponse(tasks=[task_entry]),
            )
            stream_events: list[events.Event] = [
                events.TaskStartEvent(session_id="main", timestamp=t0, model_id="m"),
                events.AssistantTextStartEvent(session_id="main", timestamp=t0 + 1.0),
                events.AssistantTextDeltaEvent(
                    session_id="main", timestamp=t0 + 1.1, content="FIRST PARAGRAPH\n\nOPEN "
                ),
                task_result,
                events.TaskStartEvent(
                    session_id="child-1",
                    parent_session_id="main",
                    timestamp=t0 + 10.0,
                    sub_agent_state=child_state,
                    model_id="m",
                ),
                events.ToolCallEvent(
                    session_id="child-1",
                    timestamp=t0 + 400.0,
                    tool_call_id="tc-1",
                    tool_name=tools.READ,
                    arguments=json.dumps({"file_path": "src/a.py"}),
                ),
                events.ToolResultEvent(
                    session_id="child-1",
                    timestamp=t0 + 400.2,
                    tool_call_id="tc-1",
                    tool_name=tools.READ,
                    result="1→x = 1",
                    status="success",
                ),
                events.AssistantTextDeltaEvent(session_id="main", timestamp=t0 + 401.0, content="SECOND PARAGRAPH"),
                events.AssistantTextEndEvent(session_id="main", timestamp=t0 + 402.0),
                events.TaskFinishEvent(session_id="main", timestamp=t0 + 403.0, task_result="done"),
            ]
            for ev in stream_events:
                await display.consume_envelope(make_envelope(ev))

            live = capsys.readouterr().out
            await display.consume_envelope(make_envelope(events.RefreshDisplayEvent(session_id="main")))
            rebuilt = writes[-1][0]

            for label, output in (("live", live), ("rebuilt", rebuilt)):
                idx_first = output.index("FIRST PARAGRAPH")
                idx_task = output.index("pytest run")
                idx_marker = output.rindex("⏱")
                idx_read = output.index("./src/a.py")
                idx_second = output.index("SECOND PARAGRAPH")
                assert idx_first < idx_task < idx_marker < idx_read < idx_second, (
                    f"{label} ordering mismatch:\n{output}"
                )
        finally:
            await display.stop()

    asyncio.run(run())


def test_sub_agent_length_continuation_replies_not_duplicated_on_finish() -> None:
    detail = TranscriptDetail(Detail.FULL)
    machine = DisplayStateMachine(detail=detail)
    buf = io.StringIO()
    renderer = TUICommandRenderer(detail=detail)
    renderer.console = Console(file=buf, width=100, force_terminal=False, theme=get_theme().app_theme)

    child_state = SubAgentState(sub_agent_type="finder", sub_agent_desc="audit", sub_agent_prompt="check")
    seq: list[events.Event] = [
        events.TaskStartEvent(session_id="main", model_id="m"),
        events.TaskStartEvent(
            session_id="child-1", parent_session_id="main", sub_agent_state=child_state, model_id="m"
        ),
        events.AssistantTextStartEvent(session_id="child-1"),
        events.AssistantTextDeltaEvent(session_id="child-1", content="Part one."),
        events.AssistantTextEndEvent(session_id="child-1"),
        events.AssistantTextStartEvent(session_id="child-1"),
        events.AssistantTextDeltaEvent(session_id="child-1", content="Part two."),
        events.AssistantTextEndEvent(session_id="child-1"),
        events.TaskFinishEvent(session_id="child-1", task_result="Part one. Part two."),
    ]
    for ev in seq:
        asyncio.run(renderer._execute_commands(machine.transition(ev)))

    out = buf.getvalue()
    assert out.count("Part one.") == 1
    assert out.count("Part two.") == 1
    assert "done" in out


def test_interrupted_sub_agent_with_partial_result_shows_interrupted_status() -> None:
    detail = TranscriptDetail(Detail.FULL)
    machine = DisplayStateMachine(detail=detail)
    buf = io.StringIO()
    renderer = TUICommandRenderer(detail=detail)
    renderer.console = Console(file=buf, width=100, force_terminal=False, theme=get_theme().app_theme)

    child_state = SubAgentState(sub_agent_type="finder", sub_agent_desc="child", sub_agent_prompt="check")
    seq: list[events.Event] = [
        events.TaskStartEvent(session_id="main", model_id="m"),
        events.TaskStartEvent(
            session_id="child-1", parent_session_id="main", sub_agent_state=child_state, model_id="m"
        ),
        events.AssistantTextStartEvent(session_id="child-1"),
        events.AssistantTextDeltaEvent(session_id="child-1", content="partial answer"),
        events.AssistantTextEndEvent(session_id="child-1"),
        events.InterruptEvent(session_id="child-1"),
        events.TaskFinishEvent(session_id="child-1", task_result="partial answer"),
    ]
    for ev in seq:
        asyncio.run(renderer._execute_commands(machine.transition(ev)))

    out = buf.getvalue()
    assert "interrupted" in out
    assert "· done" not in out


def test_offset_read_in_full_mode_uses_captured_body_not_three_line_preview() -> None:
    raw = "\n".join(f"{n:>6}→line {n}" for n in range(2, 10))
    raw += "\n… (file has 20 lines total, next_offset=10)"
    preview = ReadPreviewUIExtra(
        lines=[ReadPreviewLine(line_no=n, content=f"line {n}") for n in (2, 3, 4)],
        remaining_lines=5,
    )
    rendered = render_full_read_result(raw, preview=preview, max_lines=10)
    assert rendered is not None
    text = _render_text(rendered)
    for n in range(2, 10):
        assert f"line {n}" in text
    assert "continue with offset 10" in text

    # Legacy fallback: empty result falls back to ReadPreviewUIExtra.
    fallback = render_full_read_result("", preview=preview, max_lines=10)
    assert fallback is not None
    fallback_text = _render_text(fallback)
    assert "line 2" in fallback_text and "line 4" in fallback_text and "5 more lines" in fallback_text


def test_read_full_result_strips_char_and_line_limit_footers_and_preserves_form_feed() -> None:
    char_limited = (
        "     1→first\n"
        "     2→before\fafter\n"
        "… (12 more lines truncated due to 20000 char limit, file has 14 lines total, "
        "use offset/limit to read other parts, next_offset=3)"
    )
    rendered_char = render_full_read_result(char_limited, preview=None, max_lines=10)
    assert rendered_char is not None
    text_char = _render_text(rendered_char, width=160)
    assert text_char.count("   2 ") == 1
    assert "   3 " not in text_char
    assert (
        "Read tool: 12 more lines truncated due to 20000 char limit, file has 14 lines total · continue with offset 3"
        in text_char
    )

    line_limited_no_next = (
        "     1→only\n"
        "… (5 more lines truncated due to 1 line limit, file has 6 lines total, "
        "use offset/limit to read other parts, next_offset=None)"
    )
    rendered_line = render_full_read_result(line_limited_no_next, preview=None, max_lines=10)
    assert rendered_line is not None
    text_line = _render_text(rendered_line)
    assert "   2 " not in text_line
    assert "Read tool: 5 more lines truncated due to 1 line limit, file has 6 lines total" in text_line
    assert "continue with offset None" not in text_line


def test_structured_tool_arguments_quotes_keys_with_newlines_or_colons() -> None:
    args = json.dumps({"nested": {"line\nbreak": "value", "a:b": 1}})
    rendered = render_generic_tool_call("CustomTool", args, detail=Detail.FULL)
    out = _render_text(rendered, width=60)
    assert '"line\\nbreak": "value"' in out
    assert '"a:b": 1' in out
    assert "\nbreak:" not in out


def test_expanded_diff_header_keeps_arrow_in_filename_as_single_link_and_supports_move_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(workspace, "_active_work_dir", tmp_path)
    monkeypatch.delenv("KLAUDE_HYPERLINKS", raising=False)

    arrow_name = "notes/Plan → Review.md"
    diff_normal = DiffUIExtra(
        files=[
            DiffFileDiff(
                file_path=arrow_name,
                lines=[DiffLine(kind="add", new_line_no=1, spans=[DiffSpan(op="insert", text="hello")])],
                stats_add=1,
            )
        ]
    )
    ev_normal = events.ToolResultEvent(
        session_id="main",
        tool_call_id="t1",
        tool_name=tools.EDIT,
        result="ok",
        status="success",
        ui_extra=diff_normal,
    )
    rendered_normal = render_tool_result(ev_normal, detail=Detail.FULL, fold_diffs=False)
    assert rendered_normal is not None
    ansi_normal = _render_text(rendered_normal, tty=True)
    uris_normal = re.findall(r"\033\]8;id=[^;]*;([^\033]+)\033\\", ansi_normal)
    assert len(uris_normal) == 1
    assert uris_normal[0] == (tmp_path / arrow_name).resolve().as_uri()

    diff_rename = DiffUIExtra(
        files=[
            DiffFileDiff(
                file_path="src/old.py",
                move_path="src/new.py",
                lines=[DiffLine(kind="add", new_line_no=1, spans=[DiffSpan(op="insert", text="x = 1")])],
                stats_add=1,
            )
        ]
    )
    ev_rename = events.ToolResultEvent(
        session_id="main",
        tool_call_id="t2",
        tool_name=tools.APPLY_PATCH,
        result="ok",
        status="success",
        ui_extra=diff_rename,
    )
    rendered_rename = render_tool_result(ev_rename, detail=Detail.FULL, fold_diffs=False)
    assert rendered_rename is not None
    ansi_rename = _render_text(rendered_rename, tty=True)
    uris_rename = re.findall(r"\033\]8;id=[^;]*;([^\033]+)\033\\", ansi_rename)
    assert uris_rename == [(tmp_path / "src/old.py").resolve().as_uri(), (tmp_path / "src/new.py").resolve().as_uri()]
