import json

import pytest
from rich.console import Console, RenderableType

from klaude_code.protocol import events, tools
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.components.tools import TOOL_SUBJECT_INDENT, render_tool_call, render_tool_result
from klaude_code.tui.transcript_detail import Detail


def _print(renderable: RenderableType | None, *, width: int = 120) -> list[str]:
    assert renderable is not None
    console = Console(width=width, force_terminal=False, theme=get_theme().app_theme)
    with console.capture() as captured:
        console.print(renderable)
    return [line.rstrip() for line in captured.get().splitlines()]


@pytest.mark.parametrize(("width", "indent"), [(60, TOOL_SUBJECT_INDENT), (15, 6)])
def test_long_tool_name_and_result_share_the_subject_column(width: int, indent: int) -> None:
    call = events.ToolCallEvent(session_id="main", tool_call_id="1", tool_name="MCP Search", arguments='{"q":"abc"}')
    result = events.ToolResultEvent(
        session_id="main", tool_call_id="1", tool_name=call.tool_name, status="success", result="answer"
    )
    assert _print(render_tool_call(call, detail=Detail.FULL), width=width) == [
        "  ⚒ MCP Search",
        " " * indent + 'q: "abc"',
    ]
    assert _print(render_tool_result(result, detail=Detail.FULL), width=width) == [" " * indent + "answer"]


def test_full_generic_call_renders_nested_json_with_typed_scalars_and_order() -> None:
    event = events.ToolCallEvent(
        session_id="main",
        tool_call_id="1",
        tool_name="Custom Tool",
        arguments=json.dumps({"payload": [{"item": "中文", "keep": True}, 42, None], "meta": {"extra": []}}),
    )
    assert _print(render_tool_call(event, detail=Detail.FULL)) == [
        "  ⚒ Custom Tool",
        "            payload:",
        "              -",
        '                item: "中文"',
        "                keep: true",
        "              - 42",
        "              - null",
        "            meta:",
        "              extra: []",
    ]
    compact = _print(render_tool_call(event, detail=Detail.COMPACT))
    assert len(compact) == 2


@pytest.mark.parametrize(("tool", "key"), [(tools.WEB_FETCH, "url"), (tools.WEB_SEARCH, "query")])
def test_full_web_call_wraps_without_losing_diagnostic_fields(tool: str, key: str) -> None:
    value = "https://example.test/" + "path-" * 35 + "END"
    event = events.ToolCallEvent(
        session_id="main", tool_call_id="1", tool_name=tool, arguments=json.dumps({key: value})
    )
    full = _print(render_tool_call(event, detail=Detail.FULL), width=36)
    first_subject = full[0][TOOL_SUBJECT_INDENT:]
    assert first_subject + "".join(line.strip() for line in full[1:]) == value
    assert all(line.startswith(" " * TOOL_SUBJECT_INDENT) for line in full[1:])
    assert not any("END" in line for line in _print(render_tool_call(event, detail=Detail.COMPACT), width=36))


@pytest.mark.parametrize("tool", [tools.MANAGE_SHELL, tools.MANAGE_TASKS])
def test_full_task_calls_include_short_diagnostic_id_without_full_uuid_noise(tool: str) -> None:
    task_id = "12345678-abcd-4321-fedc-012345678901"
    event = events.ToolCallEvent(
        session_id="main",
        tool_call_id="1",
        tool_name=tool,
        arguments=json.dumps({"action": "wait", "task_id": task_id}),
    )
    full_text = "\n".join(_print(render_tool_call(event, detail=Detail.FULL)))
    compact_text = "\n".join(_print(render_tool_call(event, detail=Detail.COMPACT)))
    assert task_id[:8] in full_text
    assert task_id not in full_text
    assert task_id not in compact_text
