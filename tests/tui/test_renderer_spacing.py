from __future__ import annotations

import asyncio
import io
from itertools import pairwise
from pathlib import Path

import pytest
from rich.console import Console
from rich.segment import Segment

from klaude_code.protocol import events, message, tools
from klaude_code.protocol.models import (
    AtFileImagesUIItem,
    DeveloperUIExtra,
    MarkdownDocUIExtra,
    SkillActivatedUIItem,
    SubAgentState,
)
from klaude_code.protocol.peer import PeerMessage
from klaude_code.tui import renderer as renderer_module
from klaude_code.tui.commands import (
    AppendAssistant,
    AppendThinking,
    EndAssistantStream,
    EndThinkingStream,
    PrintBlankLine,
    RenderCommand,
    RenderCompactToolResult,
    RenderDeveloperMessage,
    RenderError,
    RenderNotice,
    RenderSideQuestion,
    RenderSubAgentBatchSummary,
    RenderSubAgentThinking,
    RenderTaskFinish,
    RenderTaskStart,
    RenderToolCall,
    RenderToolResult,
    RenderTurnTiming,
    RenderUserMessage,
    StartAssistantStream,
    StartThinkingStream,
    SubAgentSummary,
)
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.components.sub_agent import render_sub_agent_call
from klaude_code.tui.components.tools import render_tool_call, render_tool_result
from klaude_code.tui.machine import DisplayStateMachine
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.transcript_detail import Detail


def _renderer_and_output() -> tuple[TUICommandRenderer, io.StringIO]:
    renderer = TUICommandRenderer()
    output = io.StringIO()
    renderer.console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    renderer.console.push_theme(renderer.themes.markdown_theme)
    return renderer, output


@pytest.mark.parametrize("width", [12, 18, 20, 40, 100])
@pytest.mark.parametrize("kind", ["shell", "shell_result", "bash_result"])
def test_child_tool_gutter_replaces_margin_at_all_widths(width: int, kind: str) -> None:
    renderer, output = _renderer_and_output()
    renderer.console.width = width
    renderer.register_session(
        "child", SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    )
    if kind == "shell":
        content = render_tool_call(
            events.ToolCallEvent(
                session_id="child",
                tool_call_id="call",
                tool_name=tools.MANAGE_SHELL,
                arguments='{"action":"stop","task_id":"shell-12345678"}',
            )
        )
    else:
        content = render_tool_result(
            events.ToolResultEvent(
                session_id="child",
                tool_call_id="call",
                tool_name=tools.MANAGE_SHELL if kind == "shell_result" else tools.BASH,
                result="one two three four five six seven eight nine ten",
                status="error",
            ),
            detail=Detail.FULL,
        )
    assert content is not None
    renderer.print(content)
    main_lines = output.getvalue().splitlines()
    output.seek(0)
    output.truncate()
    with renderer.session_print_context("child"):
        renderer.print(content)
    child_lines = output.getvalue().splitlines()
    assert child_lines == ["▌ " + line[2:] for line in main_lines]


@pytest.mark.parametrize(
    ("kind", "child"),
    [("launch", False)] + [(kind, child) for kind in ["warning", "send", "receive"] for child in [False, True]],
)
def test_collaboration_and_warnings_continue_tool_block(kind: str, child: bool) -> None:
    renderer, output = _renderer_and_output()
    session_id = "child" if child else "main"
    state = SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    if child:
        renderer.set_transcript_detail(Detail.FULL)
        renderer.register_session(session_id, state)

    def read(call_id: str) -> RenderToolCall:
        return RenderToolCall(
            events.ToolCallEvent(
                session_id=session_id,
                tool_call_id=call_id,
                tool_name=tools.READ,
                arguments=f'{{"file_path":"{call_id}.py"}}',
            )
        )

    if kind == "launch":
        middle = [
            RenderToolCall(
                events.ToolCallEvent(
                    session_id=session_id,
                    tool_call_id="launch",
                    tool_name=tools.AGENT,
                    arguments='{"type":"finder","description":"review"}',
                )
            ),
            # Compact TaskStart is invisible but used to flush the launch block.
            RenderTaskStart(
                events.TaskStartEvent(
                    session_id="new-child",
                    parent_session_id=session_id,
                    sub_agent_state=state,
                )
            ),
        ]
    elif kind == "warning":
        middle = [
            RenderError(
                events.ErrorEvent(
                    session_id=session_id,
                    error_message="Prompt cache break detected:\nlikely server-side",
                    can_retry=True,
                )
            )
        ]
    elif kind == "send":
        middle = [
            RenderToolCall(
                events.ToolCallEvent(
                    session_id=session_id,
                    tool_call_id="send",
                    tool_name=tools.MESSAGE_PEER,
                    arguments='{"target":"peer","body":"please review"}',
                )
            )
        ]
    else:
        peer = PeerMessage(sender_session_id="peer", sender_label="peer", recipient=session_id, body="review ready")
        middle = [
            RenderUserMessage(
                events.UserMessageEvent(
                    session_id=session_id,
                    source="peer_message",
                    content=peer.body,
                    peer_message=peer,
                )
            )
        ]

    asyncio.run(renderer.execute([read("before"), *middle, read("after")]))
    lines = output.getvalue().splitlines()
    assert any("before.py" in line for line in lines)
    assert any("after.py" in line for line in lines)
    assert all(line.strip(" ▌") for line in lines), output.getvalue()
    for line in lines:
        if "Read " in line:
            assert line.startswith("▌ " if child else "  ")
            assert line[2] not in {" ", "▌"}, line
        if kind in {"send", "receive"} and any(
            mark in line for mark in ("→ To peer", "peer · Received", "please review", "review ready")
        ):
            assert line.startswith("▌ " if child else "  ")
            if kind == "receive":
                assert line[2:4] == "│ ", line
            elif "please review" in line:
                assert line[2:6] == "  │ ", line
            else:
                assert line[2] == "→", line
    if kind in {"send", "receive"}:
        assert not any(char in output.getvalue() for char in "╭╮╰╯─")


@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
def test_child_warning_before_user_message_has_unquoted_separator(detail: Detail) -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(detail)
    renderer.register_session(
        "child", SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    )
    asyncio.run(
        renderer.execute(
            [
                RenderError(
                    events.ErrorEvent(
                        session_id="child",
                        error_message="Prompt cache break detected: likely server-side",
                        can_retry=True,
                    )
                ),
                RenderUserMessage(events.UserMessageEvent(session_id="main", content="next request")),
            ]
        )
    )
    lines = output.getvalue().splitlines()
    assert lines[0].startswith("▌ ✘ Prompt cache break detected:")
    assert lines[1] == ""
    assert "next request" in lines[2]


@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
@pytest.mark.parametrize("following", ["assistant", "thinking", "notice", "error", "summary", "timing", "stop"])
def test_child_warning_to_top_level_has_unquoted_separator(detail: Detail, following: str) -> None:
    if following == "thinking" and detail is Detail.COMPACT:
        pytest.skip("Compact thinking has no scrollback output")
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(detail)
    renderer.register_session(
        "child", SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    )
    commands: list[RenderCommand] = [
        RenderError(events.ErrorEvent(session_id="child", error_message="cache warning", can_retry=True))
    ]
    if following == "assistant":
        commands.extend([StartAssistantStream("main"), AppendAssistant("main", "answer"), EndAssistantStream("main")])
    elif following == "thinking":
        commands.extend([StartThinkingStream("main"), AppendThinking("main", "reasoning"), EndThinkingStream("main")])
    elif following == "notice":
        commands.append(RenderNotice(events.NoticeEvent(session_id="main", content="notice")))
    elif following == "error":
        commands.append(RenderError(events.ErrorEvent(session_id="main", error_message="failed", can_retry=False)))
    elif following == "summary":
        commands.append(
            RenderSubAgentBatchSummary(
                (SubAgentSummary("child", "Finder", "review", "success", None, None, 1, None, "done"),)
            )
        )
    elif following == "timing":
        commands.append(RenderTurnTiming("done", 1.0))

    async def run() -> None:
        await renderer.execute(commands)
        if following == "stop":
            await renderer.stop()

    asyncio.run(run())
    lines = output.getvalue().splitlines()
    assert lines[0].startswith("▌ ✘ cache warning")
    assert lines[1] == ""
    if following != "stop":
        assert lines[2].strip()


@pytest.mark.parametrize("same_child", [True, False])
def test_child_block_separator_only_keeps_gutter_within_same_child(same_child: bool) -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    for session_id in ("child", "other-child"):
        renderer.register_session(
            session_id, SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
        )
    asyncio.run(
        renderer.execute(
            [
                RenderError(events.ErrorEvent(session_id="child", error_message="cache warning", can_retry=True)),
                RenderSubAgentThinking("child" if same_child else "other-child", "next reasoning"),
            ]
        )
    )
    lines = output.getvalue().splitlines()
    assert lines[1] == ("▌ " if same_child else "")
    assert lines[2].startswith("▌ ")


def test_step_start_does_not_add_extra_blank_line_before_retry_error() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderUserMessage(event=events.UserMessageEvent(session_id=session_id, content="retry me")),
                RenderError(
                    event=events.ErrorEvent(session_id=session_id, error_message="Retrying 1/10", can_retry=True)
                ),
            ]
        )
    )

    rendered = output.getvalue()
    assert "✘ Retrying 1/10" in rendered


def test_existing_boundary_is_not_duplicated_before_next_input() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderUserMessage(event=events.UserMessageEvent(session_id=session_id, content="/debug")),
                RenderNotice(event=events.NoticeEvent(session_id=session_id, content="Log file: /tmp/debug.log")),
                PrintBlankLine(),
                RenderUserMessage(event=events.UserMessageEvent(session_id=session_id, content="next")),
            ]
        )
    )

    rendered = output.getvalue()
    lines = [line.rstrip() for line in rendered.splitlines()]
    notice_index = lines.index("  › Log file: /tmp/debug.log")
    assert lines[notice_index : notice_index + 3] == ["  › Log file: /tmp/debug.log", "", "❯ next"]


def test_side_question_wraps_long_answer_without_truncating() -> None:
    renderer, output = _renderer_and_output()
    answer = "这是一段需要完整换行显示的长答案。" * 20 + "保留到结尾"

    asyncio.run(
        renderer.execute(
            [
                RenderSideQuestion(
                    event=events.SideQuestionEvent(
                        session_id="main",
                        question="完整内容是什么？",
                        answer=answer,
                        cache_hit_rate=0.99,
                    )
                )
            ]
        )
    )

    rendered = output.getvalue()
    assert "保留到结尾" in rendered
    assert "…" not in rendered


def test_standard_transcript_blocks_have_exactly_one_blank_line_between_them() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderUserMessage(event=events.UserMessageEvent(session_id=session_id, content="user-a")),
                StartAssistantStream(session_id=session_id),
                AppendAssistant(session_id=session_id, content="assistant-a"),
                EndAssistantStream(session_id=session_id),
                RenderNotice(event=events.NoticeEvent(session_id=session_id, content="notice-a")),
                RenderUserMessage(event=events.UserMessageEvent(session_id=session_id, content="user-b")),
            ]
        )
    )

    lines = [line.rstrip() for line in output.getvalue().splitlines()]
    block_indexes = [
        next(index for index, line in enumerate(lines) if marker in line)
        for marker in ("user-a", "assistant-a", "notice-a", "user-b")
    ]
    for left, right in pairwise(block_indexes):
        assert lines[left + 1 : right] == [""]


def test_compact_thinking_between_tools_keeps_block_contiguous() -> None:
    """Compact mode previews reasoning in the prompt live area, not scrollback.
    Thinking between two tool calls must not break the contiguous tool block
    with a blank line."""

    renderer, output = _renderer_and_output()
    session_id = "main"

    def _bash(tool_call_id: str, command: str) -> RenderCompactToolResult:
        return RenderCompactToolResult(
            event=events.ToolResultEvent(
                session_id=session_id,
                tool_call_id=tool_call_id,
                tool_name=tools.BASH,
                result="ok",
                status="success",
            ),
            arguments=f'{{"command":"{command}"}}',
        )

    asyncio.run(
        renderer.execute(
            [
                _bash("bash-1", "ls"),
                StartThinkingStream(session_id=session_id),
                AppendThinking(session_id=session_id, content="deciding the next command"),
                EndThinkingStream(session_id=session_id),
                _bash("bash-2", "pwd"),
            ]
        )
    )
    renderer.flush_open_blocks()

    lines = [line.rstrip() for line in output.getvalue().splitlines()]
    first = next(index for index, line in enumerate(lines) if "ls" in line)
    second = next(index for index, line in enumerate(lines) if "pwd" in line)
    assert second == first + 1


def test_developer_and_tool_group_is_continuous_until_next_standard_block() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[],
                            ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="commit")]),
                        ),
                    )
                ),
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="bash-1",
                        tool_name=tools.BASH,
                        arguments='{"command":"echo hi"}',
                    )
                ),
                RenderToolResult(
                    event=events.ToolResultEvent(
                        session_id=session_id,
                        tool_call_id="bash-1",
                        tool_name=tools.BASH,
                        result="hi",
                        status="success",
                    ),
                    is_sub_agent_session=False,
                ),
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[],
                            ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="submit-pr")]),
                        ),
                    )
                ),
                RenderNotice(event=events.NoticeEvent(session_id=session_id, content="done")),
            ]
        )
    )

    lines = [line.rstrip() for line in output.getvalue().splitlines()]
    first_developer = next(index for index, line in enumerate(lines) if "commit" in line)
    second_developer = next(index for index, line in enumerate(lines) if "submit-pr" in line)
    notice = lines.index("  › done")
    assert "" not in lines[first_developer : second_developer + 1]
    assert lines[second_developer + 1 : notice] == [""]


@pytest.mark.parametrize("child", [False, True])
def test_multiline_error_continuation_uses_single_grid_indent(child: bool) -> None:
    renderer, output = _renderer_and_output()
    session_id = "child" if child else "main"
    if child:
        renderer.register_session(
            session_id, SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
        )

    asyncio.run(
        renderer.execute(
            [
                RenderError(
                    event=events.ErrorEvent(
                        session_id=session_id,
                        error_message=(
                            "Prompt cache break detected: likely server-side\n"
                            "Cached tokens: 5,120 -> 0 (drop: 5,120)\n"
                            "Report: /tmp/cache-break.txt"
                        ),
                        can_retry=True,
                    )
                ),
            ]
        )
    )

    rendered = output.getvalue()
    lines = rendered.splitlines()
    prefix = "▌ " if child else "  "
    assert lines[0].rstrip() == prefix + "✘ Prompt cache break detected: likely server-side"
    assert lines[1].rstrip() == prefix + "  Cached tokens: 5,120 -> 0 (drop: 5,120)"
    assert lines[2].rstrip() == prefix + "  Report: /tmp/cache-break.txt"


@pytest.mark.parametrize("child", [False, True])
@pytest.mark.parametrize("can_retry", [False, True])
@pytest.mark.parametrize("line_count", [6, 7, 12])
def test_long_error_keeps_first_and_last_three_lines(child: bool, can_retry: bool, line_count: int) -> None:
    renderer, output = _renderer_and_output()
    if child and not can_retry:
        renderer.set_transcript_detail(Detail.FULL)
    session_id = "child" if child else "main"
    if child:
        renderer.register_session(
            session_id, SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
        )
    source_lines = [f"error line {index}" for index in range(line_count)]
    event = events.ErrorEvent(session_id=session_id, error_message="\n".join(source_lines), can_retry=can_retry)

    renderer.display_error(event)

    lines = [line.strip(" ▌✘") for line in output.getvalue().splitlines() if line.strip()]
    expected = source_lines
    if line_count > 6:
        expected = [*source_lines[:3], f"… (more {line_count - 6} lines)", *source_lines[-3:]]
    if child and not can_retry:
        expected = [*expected, "Finder  review · error"]
    assert lines == expected
    assert event.error_message == "\n".join(source_lines)


@pytest.mark.parametrize("child", [False, True])
def test_wrapped_retry_aligns_with_tool_indent(child: bool) -> None:
    renderer, output = _renderer_and_output()
    renderer.console.width = 40
    session_id = "child" if child else "main"
    if child:
        renderer.register_session(
            session_id, SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
        )
    renderer.display_error(
        events.ErrorEvent(
            session_id=session_id,
            error_message="Retrying 1/5 in 1.0s - upstream connect error before headers: connection timeout",
            can_retry=True,
        )
    )
    lines = output.getvalue().splitlines()
    prefix = "▌ " if child else "  "
    assert lines[0].startswith(prefix + "✘ Retrying")
    assert len(lines) > 1
    assert all(line.startswith(prefix + "  ") for line in lines[1:])
    assert "connection timeout" in " ".join(line.strip(" ▌") for line in lines)


def test_developer_messages_stay_grouped_until_step_boundary() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[],
                            ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="commit")]),
                        ),
                    )
                ),
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[],
                            ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="submit-pr")]),
                        ),
                    )
                ),
                PrintBlankLine(),
            ]
        )
    )

    rendered = output.getvalue()
    assert "  + Activated skill commit\n  + Activated skill submit-pr\n\n" in rendered
    assert "+ Activated skill commit\n\n+ Activated skill submit-pr" not in rendered


def test_hidden_todo_call_transitions_developer_block_to_tool_block() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[],
                            ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="commit")]),
                        ),
                    )
                ),
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="todo-1",
                        tool_name=tools.TODO_WRITE,
                        arguments='{"todos":[]}',
                    )
                ),
                RenderToolResult(
                    event=events.ToolResultEvent(
                        session_id=session_id,
                        tool_call_id="todo-1",
                        tool_name=tools.TODO_WRITE,
                        result="Updated todos",
                        status="success",
                    ),
                    is_sub_agent_session=False,
                ),
                StartAssistantStream(session_id=session_id),
                AppendAssistant(session_id=session_id, content="done"),
                EndAssistantStream(session_id=session_id),
            ]
        )
    )

    lines = output.getvalue().splitlines()
    panel_end = next(index for index, line in enumerate(lines) if "╰" in line)
    assert lines[panel_end : panel_end + 3] == ["    ╰────────────────╯", "", "● done"]


def test_todo_result_stays_grouped_with_following_tool() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="todo-1",
                        tool_name=tools.TODO_WRITE,
                        arguments='{"todos":[]}',
                    )
                ),
                RenderToolResult(
                    event=events.ToolResultEvent(
                        session_id=session_id,
                        tool_call_id="todo-1",
                        tool_name=tools.TODO_WRITE,
                        result="Updated todos",
                        status="success",
                    ),
                    is_sub_agent_session=False,
                ),
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="bash-1",
                        tool_name=tools.BASH,
                        arguments='{"command":"uv run pytest"}',
                    )
                ),
            ]
        )
    )
    renderer.flush_open_blocks()

    lines = output.getvalue().splitlines()
    panel_end = next(index for index, line in enumerate(lines) if "╰" in line)
    assert lines[panel_end + 1].startswith("  $ Bash")


def test_sub_agent_blank_line_keeps_quote_prefix() -> None:
    renderer, output = _renderer_and_output()
    session_id = "sub-1"
    renderer.register_session(
        session_id,
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )

    asyncio.run(renderer.execute([PrintBlankLine(session_id=session_id)]))

    assert output.getvalue() == "▌ \n"


def test_sub_agent_finish_result_does_not_include_trailing_quote_blank_line() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    session_id = "sub-1"

    asyncio.run(
        renderer.execute(
            [
                RenderTaskStart(
                    event=events.TaskStartEvent(
                        session_id=session_id,
                        model_id="test-model",
                        sub_agent_state=SubAgentState(
                            sub_agent_type="finder",
                            sub_agent_desc="searching",
                            sub_agent_prompt="prompt",
                        ),
                    )
                ),
                RenderTaskFinish(event=events.TaskFinishEvent(session_id=session_id, task_result="done")),
            ]
        )
    )

    assert [line.rstrip() for line in output.getvalue().splitlines()][-2:] == ["▌ Finder  searching · done", "▌   done"]


def test_sub_agent_finish_blank_line_after_result_is_not_quoted() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    main_session = "main"
    sub_session = "sub-1"

    commands = [
        *machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model")),
        *machine.transition(
            events.TaskStartEvent(
                session_id=sub_session,
                model_id="test-model",
                sub_agent_state=SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc="searching",
                    sub_agent_prompt="prompt",
                ),
            )
        ),
        *machine.transition(events.TaskFinishEvent(session_id=sub_session, task_result="done")),
    ]

    asyncio.run(renderer.execute(commands))

    lines = output.getvalue().splitlines()
    assert [line.rstrip() for line in lines[-3:-1]] == ["▌ Finder  searching · done", "▌   done"]
    assert lines[-1] == ""


def test_sub_agent_developer_and_tool_blocks_have_no_blank_lines_between_them() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    session_id = "sub-1"
    renderer.register_session(
        session_id,
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )

    asyncio.run(
        renderer.execute(
            [
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[], ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="commit")])
                        ),
                    )
                ),
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="tool-1",
                        tool_name=tools.READ,
                        arguments='{"file_path":"gpt-image-gen/SKILL.md","limit":1}',
                    )
                ),
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[], ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="submit-pr")])
                        ),
                    )
                ),
            ]
        )
    )

    rendered = output.getvalue()
    assert "▌ + Activated skill commit\n▌ → Read" in rendered
    assert "▌ → Read Skill" in rendered
    assert "SKILL.md 1:1\n▌ + Activated skill submit-pr" in rendered
    assert "commit\n▌ \n▌ → Read" not in rendered
    assert "SKILL.md 1:1\n▌ \n▌ + Activated skill submit-pr" not in rendered


def test_sub_agent_block_flush_can_force_top_level_blank_line() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    session_id = "sub-1"
    renderer.register_session(
        session_id,
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )

    asyncio.run(
        renderer.execute(
            [
                RenderDeveloperMessage(
                    event=events.DeveloperMessageEvent(
                        session_id=session_id,
                        item=message.DeveloperMessage(
                            parts=[], ui_extra=DeveloperUIExtra(items=[SkillActivatedUIItem(name="commit")])
                        ),
                    )
                )
            ]
        )
    )
    renderer.flush_open_blocks(scoped=False)

    assert output.getvalue().endswith("▌ + Activated skill commit\n\n")
    assert not output.getvalue().endswith("▌ + Activated skill commit\n▌ \n")


def test_sub_agent_message_quote_ends_without_gutter_only_line() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    session_id = "sub-1"
    renderer.register_session(
        session_id,
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )

    asyncio.run(
        renderer.execute(
            [
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="message-1",
                        tool_name=tools.MESSAGE_PEER,
                        arguments='{"target":"main","body":"hello"}',
                    )
                ),
            ]
        )
    )
    rendered = output.getvalue()
    assert "▌ → To main" in rendered
    assert rendered.splitlines()[-1].rstrip() == "▌   │ hello"
    assert "▌ \n" not in rendered


def test_sub_agent_tool_group_flush_keeps_quote_prefix() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    session_id = "sub-1"
    renderer.register_session(
        session_id,
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )

    asyncio.run(
        renderer.execute(
            [
                RenderToolResult(
                    event=events.ToolResultEvent(
                        session_id=session_id,
                        tool_call_id="tool-1",
                        tool_name=tools.BASH,
                        result="done",
                        status="success",
                    ),
                    is_sub_agent_session=True,
                ),
            ]
        )
    )
    renderer.flush_open_blocks()

    assert output.getvalue().endswith("▌           done\n▌ \n")


def test_tool_call_and_result_stay_grouped_until_next_visible_block() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="tool-1",
                        tool_name=tools.BASH,
                        arguments='{"command":"echo hi"}',
                    )
                ),
                RenderToolResult(
                    event=events.ToolResultEvent(
                        session_id=session_id,
                        tool_call_id="tool-1",
                        tool_name=tools.BASH,
                        result="hi",
                        status="success",
                    ),
                    is_sub_agent_session=False,
                ),
                RenderUserMessage(event=events.UserMessageEvent(session_id=session_id, content="next")),
            ]
        )
    )

    rendered = output.getvalue()
    assert "next" in rendered
    assert "\n\n└ hi" not in rendered


def test_stream_end_emits_single_blank_line_in_interactive_mode() -> None:
    renderer, output = _renderer_and_output()
    session_id = "main"
    # Thinking only reaches the transcript in expanded mode; compact previews it
    # below the prompt instead.
    renderer.set_transcript_detail(Detail.FULL)

    asyncio.run(
        renderer.execute(
            [
                StartAssistantStream(session_id=session_id),
                AppendAssistant(session_id=session_id, content="hello"),
                EndAssistantStream(session_id=session_id),
                StartThinkingStream(session_id=session_id),
                AppendThinking(session_id=session_id, content="thinking"),
                EndThinkingStream(session_id=session_id),
            ]
        )
    )

    rendered = output.getvalue()
    assert "● hello\n\n∵ thinking" in rendered
    assert "● hello\n\n\n∵ thinking" not in rendered


def test_sub_agent_thinking_content_uses_scoped_quote() -> None:
    renderer, output = _renderer_and_output()
    session_id = "sub-1"
    renderer.register_session(
        session_id,
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )

    asyncio.run(
        renderer.execute(
            [
                RenderSubAgentThinking(
                    session_id=session_id,
                    content="Full reasoning\n\n- first detail\n- second detail",
                ),
            ]
        )
    )

    rendered = output.getvalue()
    assert "▌ ∵ Full reasoning" in rendered
    assert "▌    • first detail" in rendered
    assert "▌    • second detail" in rendered
    assert "Thought for" not in rendered


def test_child_thinking_leaves_one_scoped_row_before_adjacent_tools() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    child = "child"
    renderer.register_session(
        child, SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    )
    commands: list[RenderCommand] = [RenderSubAgentThinking(session_id=child, content="**Check the inputs**")]
    for name in ("before.py", "after.py"):
        commands.append(
            RenderToolCall(
                event=events.ToolCallEvent(
                    session_id=child, tool_call_id=name, tool_name=tools.READ, arguments=f'{{"file_path":"{name}"}}'
                )
            )
        )
    asyncio.run(renderer.execute(commands))
    thinking, separator, first_tool, second_tool = output.getvalue().splitlines()
    assert thinking.rstrip() == "▌ ∵ Check the inputs"
    assert separator == "▌ "
    assert first_tool.startswith("▌ → Read") and "before.py" in first_tool
    assert second_tool.startswith("▌ → Read") and "after.py" in second_tool


@pytest.mark.parametrize("child", [False, True])
def test_compaction_summary_uses_one_outer_separator_and_aligned_body(child: bool) -> None:
    renderer, output = _renderer_and_output()
    renderer.register_session(
        "child", SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    )
    session_id = "child" if child else "main"
    renderer.display_compaction_summary("**summary**", (("Read", 2, "file.py"),), session_id=session_id)
    gutter = "▌ " if child else ""
    assert [line.rstrip() for line in output.getvalue().splitlines()] == [
        gutter.rstrip(),
        f"{gutter}※ Context Compacted",
        f"{gutter}  summary",
        f"{gutter}  Kept uncompacted: Read x 2",
        gutter.rstrip(),
    ]


def test_child_developer_image_anchor_and_missing_file_share_its_gutter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    renderer.console.width = 200
    child = "child"
    renderer.register_session(
        child, SubAgentState(sub_agent_type="finder", sub_agent_desc="review", sub_agent_prompt="")
    )
    path = tmp_path / "present.png"
    path.touch()
    missing = tmp_path / "missing.png"
    captures: list[str] = []

    def record_image(file_path: str, *, file: io.StringIO) -> None:
        captures.append(file_path)
        file.write("<image>\n")

    monkeypatch.setattr(renderer_module, "print_kitty_image", record_image)
    event = events.DeveloperMessageEvent(
        session_id=child,
        item=message.DeveloperMessage(
            parts=[], ui_extra=DeveloperUIExtra(items=[AtFileImagesUIItem(paths=[str(path), str(missing)])])
        ),
    )
    asyncio.run(
        renderer.execute(
            [
                RenderDeveloperMessage(event=event),
                RenderNotice(event=events.NoticeEvent(session_id=child, content="Child note")),
            ]
        )
    )
    lines = output.getvalue().splitlines()
    anchors = [line for line in lines if line.startswith("▌ + Attached image")]
    assert len(anchors) == 2 and "present.png" in anchors[0] and "missing.png" in anchors[1]
    assert captures == [str(path)] and lines.index(anchors[0]) < lines.index("<image>")
    assert any(line.startswith("▌           Image not found:") and "missing.png" in line for line in lines)
    assert any(line.rstrip() == "▌ › Child note" for line in lines)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width", [32, 100])
def test_compact_sub_agent_summary_shows_model_and_success_ellipsis(theme: str, width: int) -> None:
    renderer, output = _renderer_and_output()
    renderer.set_theme(theme)
    renderer.console.width = width
    renderer.console.record = True
    renderer.register_session(
        "sub-success",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="search", sub_agent_prompt="prompt"),
    )
    renderer.register_session(
        "sub-error",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="fail", sub_agent_prompt="prompt"),
    )
    renderer.display_tool_call_result(
        events.ToolResultEvent(
            session_id="sub-success",
            tool_call_id="write",
            tool_name=tools.WRITE,
            result="ok",
            status="success",
            ui_extra=MarkdownDocUIExtra(file_path="notes.md", content="done"),
        ),
        is_sub_agent=True,
    )

    asyncio.run(
        renderer.execute(
            [
                RenderSubAgentBatchSummary(
                    summaries=(
                        SubAgentSummary(
                            session_id="sub-success",
                            title="Finder",
                            description="search",
                            status="success",
                            model_id="gpt-5.6-luna",
                            effort="high",
                            duration_s=12.0,
                            tool_count=3,
                            token_count=1200,
                            result_summary="Found the path.\nSecond line.\nThird line.\nHidden line.",
                        ),
                        SubAgentSummary(
                            session_id="sub-error",
                            title="Finder",
                            description="fail",
                            status="error",
                            model_id="gpt-5.6-luna",
                            duration_s=4.0,
                            tool_count=1,
                            token_count=None,
                            result_summary="Child failed",
                        ),
                    )
                )
            ]
        )
    )
    renderer.print("ordinary output")

    rendered = output.getvalue()
    if width == 100:
        assert "gpt-5.6-luna high · 12s · 3 tools · 1.2K tokens" in rendered
    assert "▌ ↳ Found the path." in rendered
    assert "Third line.…" in rendered
    assert "Hidden line." not in rendered
    assert "Child failed…" not in rendered
    assert "± 1 file" in rendered and "./notes.md" in rendered

    identities = [renderer._get_session_sub_agent_color(session_id) for session_id in ("sub-success", "sub-error")]
    assert identities[0].bgcolor != identities[1].bgcolor
    identity = identities[0]
    block_lines = [0, 0]
    for line in Segment.split_lines(renderer.console._record_buffer):
        text = "".join(segment.text for segment in line)
        if "Finder fail" in text:
            identity = identities[1]
        if text.startswith("▌ "):
            block_lines[identities.index(identity)] += 1
            assert Segment.get_line_length(line) == width
            assert all(segment.style and segment.style.bgcolor == identity.bgcolor for segment in line)
            assert line[0].style and line[0].style.color == identity.color
            if "Found the path." in text:
                body = next(segment for segment in line if "Found the path." in segment.text)
                assert body.style and body.style.color == renderer.console.get_style(ThemeKey.TOOL_RESULT).color
        else:
            assert all(segment.style is None or segment.style.bgcolor is None for segment in line)
    assert block_lines == [6, 2]


def test_compact_sub_agent_summary_before_list_has_one_blank_line() -> None:
    renderer, output = _renderer_and_output()
    renderer.register_session(
        "sub-success",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="search", sub_agent_prompt="prompt"),
    )

    asyncio.run(
        renderer.execute(
            [
                RenderSubAgentBatchSummary(
                    summaries=(
                        SubAgentSummary(
                            session_id="sub-success",
                            title="Finder",
                            description="search",
                            status="success",
                            model_id="gpt-5.6-luna",
                            duration_s=1.0,
                            tool_count=1,
                            token_count=100,
                            result_summary="Found it.",
                        ),
                    )
                ),
                StartAssistantStream(session_id="main"),
                AppendAssistant(session_id="main", content="- first\n- second"),
                EndAssistantStream(session_id="main"),
            ]
        )
    )

    lines = output.getvalue().splitlines()
    summary_index = next(index for index, line in enumerate(lines) if "Found it." in line)
    assistant_index = next(index for index, line in enumerate(lines) if "first" in line)
    assert lines[summary_index + 1 : assistant_index] == [""]


def test_replay_stream_end_emits_single_blank_line_before_tool_call() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_replay_mode(True)
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                StartAssistantStream(session_id=session_id),
                AppendAssistant(session_id=session_id, content="hello"),
                EndAssistantStream(session_id=session_id),
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="tool-1",
                        tool_name=tools.APPLY_PATCH,
                        arguments="{}",
                    )
                ),
            ]
        )
    )

    rendered = output.getvalue()
    assert "● hello\n\n  ± Patch" in rendered
    assert "● hello\n\n\n± Patch" not in rendered


def test_step_start_keeps_consecutive_tool_steps_grouped_until_assistant_message() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    machine = DisplayStateMachine()
    session_id = "main"

    asyncio.run(
        renderer.execute(
            [
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="tool-1",
                        tool_name=tools.BASH,
                        arguments='{"command":"one"}',
                    )
                )
            ]
        )
    )

    commands = machine.transition(events.StepStartEvent(session_id=session_id))
    asyncio.run(renderer.execute(commands))

    asyncio.run(
        renderer.execute(
            [
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id=session_id,
                        tool_call_id="tool-2",
                        tool_name=tools.BASH,
                        arguments='{"command":"two"}',
                    )
                ),
                StartAssistantStream(session_id=session_id),
                AppendAssistant(session_id=session_id, content="done"),
                EndAssistantStream(session_id=session_id),
            ]
        )
    )

    assert "  $ Bash    one\n  $ Bash    two\n\n● done\n\n" in output.getvalue()


def test_replay_step_start_keeps_consecutive_tool_steps_grouped() -> None:
    renderer, output = _renderer_and_output()
    renderer.set_transcript_detail(Detail.FULL)
    machine = DisplayStateMachine()
    session_id = "main"

    commands = [
        RenderToolCall(
            event=events.ToolCallEvent(
                session_id=session_id,
                tool_call_id="tool-1",
                tool_name=tools.BASH,
                arguments='{"command":"one"}',
            )
        ),
        RenderToolResult(
            event=events.ToolResultEvent(
                session_id=session_id,
                tool_call_id="tool-1",
                tool_name=tools.BASH,
                result="one",
                status="success",
                is_last_in_step=True,
            ),
            is_sub_agent_session=False,
        ),
        *machine.transition_rebuild(events.StepStartEvent(session_id=session_id)),
        RenderToolCall(
            event=events.ToolCallEvent(
                session_id=session_id,
                tool_call_id="tool-2",
                tool_name=tools.BASH,
                arguments='{"command":"two"}',
            )
        ),
    ]

    asyncio.run(renderer.execute(commands))

    assert "    one\n  $ Bash    two" in output.getvalue()


def test_sub_agent_call_prompt_renders_as_markdown() -> None:
    renderer, output = _renderer_and_output()

    renderer.console.print(
        render_sub_agent_call(
            SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="## Plan\n\n- item",
            ),
            code_theme="monokai",
            effective_model="gpt-5.4-mini",
            effective_effort="high",
        )
    )

    rendered = output.getvalue()
    assert "## Plan" not in rendered
    assert "Plan" in rendered
    assert " • item" in rendered
    assert "[model default: gpt-5.4-mini high]" in rendered


def test_sub_agent_call_identifies_model_override() -> None:
    renderer, output = _renderer_and_output()

    renderer.console.print(
        render_sub_agent_call(
            SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="Find it",
                model="sonnet:high@anthropic",
            ),
            effective_model="claude-sonnet-4-6",
            effective_effort="high",
        )
    )

    rendered = output.getvalue()
    assert "[model override: sonnet:high@anthropic]" in rendered
    assert "high@anthropic high" not in rendered
    assert "model default" not in rendered


def test_assistant_start_after_tool_does_not_commit_separator_before_text() -> None:
    renderer, output = _renderer_and_output()
    asyncio.run(
        renderer.execute(
            [
                RenderToolCall(
                    event=events.ToolCallEvent(
                        session_id="main",
                        tool_call_id="tool-1",
                        tool_name=tools.READ,
                        arguments='{"file_path":"example.py"}',
                    )
                )
            ]
        )
    )
    after_tool = output.getvalue()
    asyncio.run(renderer.execute([StartAssistantStream(session_id="main")]))
    assert output.getvalue() == after_tool
    asyncio.run(
        renderer.execute(
            [
                AppendAssistant(session_id="main", content="The answer."),
                EndAssistantStream(session_id="main"),
            ]
        )
    )
    assert output.getvalue().removeprefix(after_tool).startswith("\n")
    assert "The answer." in output.getvalue()
