import asyncio
import io
from typing import Literal

import pytest
from rich.console import Console
from rich.text import Text

from klaude_code.protocol import events, tools
from klaude_code.protocol.models import SubAgentState
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.components.sub_agent import render_sub_agent_call, render_sub_agent_result
from klaude_code.tui.components.tools import SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES
from klaude_code.tui.machine import DisplayStateMachine
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail


def _render(renderable: object, *, width: int = 100) -> str:
    output = io.StringIO()
    Console(file=output, width=width, force_terminal=False, theme=get_theme().app_theme).print(renderable)
    return output.getvalue()


def _child_start(session_id: str, parent: str = "main") -> events.TaskStartEvent:
    return events.TaskStartEvent(
        session_id=session_id,
        parent_session_id=parent,
        sub_agent_state=SubAgentState(
            sub_agent_type="finder", sub_agent_desc=session_id, sub_agent_prompt="Inspect files"
        ),
    )


def _render_events(*script: events.Event, detail: Detail = Detail.FULL, color: bool = False) -> str:
    shared = TranscriptDetail(detail)
    machine = DisplayStateMachine(shared)
    renderer = TUICommandRenderer(theme="dark", detail=shared)
    output = io.StringIO()
    renderer.console = Console(
        file=output,
        width=100,
        force_terminal=color,
        no_color=False,
        color_system="truecolor" if color else None,
        theme=renderer.themes.app_theme,
    )
    renderer.console.push_theme(renderer.themes.markdown_theme)

    async def scenario() -> None:
        for event in (events.TaskStartEvent(session_id="main"), *script):
            await renderer.execute(machine.transition(event))

    asyncio.run(scenario())
    return output.getvalue()


@pytest.mark.parametrize("delivery", ["snapshot", "stream", "both"])
def test_full_child_replies_are_markdown_with_an_independent_finish_line(delivery: str) -> None:
    script: list[events.Event] = [_child_start("child")]
    for response_id, content in (("first", "**I will inspect the file**"), ("last", "**Inspection complete**")):
        if response_id == "last":
            script.extend(
                [
                    events.ToolCallEvent(
                        session_id="child",
                        tool_call_id="read",
                        tool_name=tools.READ,
                        arguments='{"file_path":"child.py"}',
                    ),
                    events.StepStartEvent(session_id="child"),
                ]
            )
        if delivery != "snapshot":
            script.extend(
                [
                    events.AssistantTextStartEvent(session_id="child", response_id=response_id),
                    events.AssistantTextDeltaEvent(session_id="child", response_id=response_id, content=content[:7]),
                    events.AssistantTextDeltaEvent(session_id="child", response_id=response_id, content=content[7:]),
                    events.AssistantTextEndEvent(session_id="child", response_id=response_id),
                ]
            )
        if delivery != "stream":
            script.append(events.ResponseCompleteEvent(session_id="child", response_id=response_id, content=content))
    script.append(events.TaskFinishEvent(session_id="child", task_result="**Inspection complete**"))

    rendered = _render_events(*script)
    expected = ("▌ ● I will inspect the file", "child.py", "▌ ● Inspection complete", "child · done")
    assert [rendered.index(mark) for mark in expected] == sorted(rendered.index(mark) for mark in expected)
    assert rendered.count("I will inspect the file") == rendered.count("Inspection complete") == 1
    compact = _render_events(*script, detail=Detail.COMPACT)
    assert "I will inspect the file" not in compact
    assert "Inspection complete" in compact


@pytest.mark.parametrize(
    ("finish", "status"),
    [
        (events.TaskFinishEvent(session_id="child", task_result="**Done**"), "done"),
        (events.TaskFinishEvent(session_id="child", task_result=""), "done"),
        (events.TaskFinishEvent(session_id="child", task_result="task cancelled"), "interrupted"),
        (events.ErrorEvent(session_id="child", error_message="Child failed", can_retry=False), "error"),
    ],
)
def test_nested_child_start_and_finish_share_identity(finish: events.Event, status: str) -> None:
    rendered = _render_events(_child_start("parent"), _child_start("child", "parent"), finish)
    rows = [line.rstrip() for line in rendered.splitlines() if "parent › child" in line]
    assert len(rows) == 2
    assert rows[0].startswith("▌ Finder  parent › child")
    assert rows[1] == f"▌ Finder  parent › child · {status}"
    if isinstance(finish, events.TaskFinishEvent) and finish.task_result == "**Done**":
        assert "▌   Done" in [line.rstrip() for line in rendered.splitlines()]
    if status == "error":
        assert "▌ ✘ Child failed" in [line.rstrip() for line in rendered.splitlines()]


@pytest.mark.parametrize("status", ["error", "aborted", "success"])
def test_full_child_tool_result_body_uses_the_same_column(status: Literal["error", "aborted", "success"]) -> None:
    rendered = _render_events(
        _child_start("child"),
        events.ToolResultEvent(
            session_id="child", tool_call_id="run", tool_name=tools.BASH, status=status, result="Child tool output"
        ),
        color=True,
    )
    row = next(line for line in rendered.splitlines() if "Child tool output" in line)
    text = Text.from_ansi(row)
    assert text.plain.rstrip() == "▌           Child tool output"
    if status != "success":
        renderer_theme = get_theme("dark").app_theme
        expected_style = renderer_theme.styles["interrupt" if status == "aborted" else "error"]
        span = next(span for span in text.spans if span.start <= 12 < span.end)
        assert Console().get_style(span.style).color == expected_style.color


def test_full_sub_agent_prompt_and_result_keep_all_lines() -> None:
    prompt = "\n".join(f"prompt line {index}" for index in range(25))
    result = "\n".join(f"result line {index}" for index in range(15))
    state = SubAgentState(
        sub_agent_type="finder",
        sub_agent_desc="searching",
        sub_agent_prompt=prompt,
    )

    full_call = _render(render_sub_agent_call(state))
    full_result = _render(render_sub_agent_result(state, result, status="done", color=None, code_theme="monokai"))

    assert "prompt line 24" in full_call
    assert "more" not in full_call
    assert "result line 14" in full_result
    assert "more" not in full_result


def test_full_sub_agent_error_keeps_configured_lines() -> None:
    renderer = TUICommandRenderer()
    renderer.set_transcript_detail(Detail.FULL)
    output = io.StringIO()
    renderer.console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    renderer.console.push_theme(renderer.themes.markdown_theme)
    total_lines = SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES + 10
    head_count = SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES // 2
    tail_start = total_lines - (SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES - head_count)
    result = "\n".join(f"error line {index}" for index in range(total_lines))
    event = events.ToolResultEvent(
        session_id="sub-1",
        tool_call_id="bash-1",
        tool_name=tools.BASH,
        result=result,
        status="error",
    )

    assert renderer.display_tool_call_result(event, is_sub_agent=True) is True

    rendered = output.getvalue()
    assert "error line 0" in rendered
    assert f"error line {head_count - 1}" in rendered
    assert f"error line {head_count}" not in rendered
    assert f"error line {tail_start - 1}" not in rendered
    assert f"error line {tail_start}" in rendered
    assert f"error line {total_lines - 1}" in rendered
    assert "… (more 10 lines)" in rendered


def test_full_sub_agent_tool_result_keeps_configured_lines_with_head_and_tail() -> None:
    renderer = TUICommandRenderer()
    renderer.set_transcript_detail(Detail.FULL)
    output = io.StringIO()
    renderer.console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    total_lines = SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES + 10
    head_count = SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES // 2
    tail_start = total_lines - (SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES - head_count)
    result = "\n".join(f"line-{index}" for index in range(total_lines))
    event = events.ToolResultEvent(
        session_id="sub-1",
        tool_call_id="bash-1",
        tool_name=tools.BASH,
        result=result,
        status="success",
    )

    assert renderer.display_tool_call_result(event, is_sub_agent=True) is True

    rendered = output.getvalue()
    assert f"line-{head_count - 1}" in rendered
    assert f"line-{head_count}" not in rendered
    assert f"line-{tail_start - 1}" not in rendered
    assert f"line-{tail_start}" in rendered
    assert f"line-{total_lines - 1}" in rendered
    assert "… (more 10 lines)" in rendered
