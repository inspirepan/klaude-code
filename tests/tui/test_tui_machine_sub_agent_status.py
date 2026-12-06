from __future__ import annotations

import os
from collections.abc import Sequence

import pytest
from rich.text import Text

from klaude_code.protocol import events, tools
from klaude_code.protocol.models import (
    BashUIExtra,
    SessionIdUIExtra,
    SubAgentState,
    TaskMetadata,
    TaskMetadataItem,
    TodoItem,
    TodoListUIExtra,
    TodoUIExtra,
    Usage,
)
from klaude_code.protocol.models.sub_agent import SubAgentExecutionModel
from klaude_code.tui import machine as machine_module
from klaude_code.tui.commands import (
    AppendBashCommandOutput,
    DynamicSeparatorText,
    PrintBlankLine,
    RenderBashCommandEnd,
    RenderCommand,
    RenderCompactToolResult,
    RenderSubAgentBatchSummary,
    RenderSubAgentThinking,
    RenderTaskFinish,
    RenderToolResult,
    SpinnerStart,
    SpinnerStatusLine,
    SpinnerStop,
    SpinnerUpdate,
)
from klaude_code.tui.components.rich.status import DynamicText, ResponsiveDynamicText
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.machine import DisplayStateMachine
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail


def _last_spinner_update(cmds: Sequence[RenderCommand]) -> SpinnerUpdate:
    for cmd in reversed(cmds):
        if isinstance(cmd, SpinnerUpdate):
            return cmd
    raise AssertionError("SpinnerUpdate not found")


def _agent_rows(update: SpinnerUpdate) -> tuple[SpinnerStatusLine, ...]:
    """Status rows without the main agent's own spinner row that heads them."""
    lines = update.status_lines
    start = 0
    while start < len(lines) and lines[start].session_id is None:
        start += 1
    return lines if start == len(lines) else lines[start:]


def _line_plain(line: object) -> str:
    if isinstance(line, SpinnerStatusLine):
        return _line_plain(line.text)
    if isinstance(line, Text):
        return line.plain
    plain = getattr(line, "plain", None)
    if isinstance(plain, str):
        return plain
    return str(line)


def _right_plain(update: SpinnerUpdate) -> str:
    right = update.right_text
    if right is None:
        return ""
    render = getattr(right, "render", None)
    if callable(render):
        rendered = render(narrow=False)
        if isinstance(rendered, Text):
            return rendered.plain
    plain = getattr(right, "plain", None)
    if isinstance(plain, str):
        return plain
    return str(right)


def test_sub_agent_status_lines_hide_main_reasoning() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(events.ThinkingStartEvent(session_id=main_session))

    cmds = machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching xxxxx",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
            effort="medium",
        )
    )
    update = _last_spinner_update(cmds)

    assert _agent_rows(update)[0].session_id == sub_session
    lines = [_line_plain(line) for line in _agent_rows(update)]
    assert lines == [
        "Finder searching xxxxx · test-model medium · Running… · 0s",
        "Initializing…",
    ]
    first_line = _agent_rows(update)[0].text
    if isinstance(first_line, DynamicText):
        first_line = first_line.snapshot()
    assert isinstance(first_line, Text)
    assert any(
        span.style == "italic" and first_line.plain[span.start : span.end] == "searching xxxxx"
        for span in first_line.spans
    )
    assert any(
        span.style == ThemeKey.STATUS_TEXT and first_line.plain[span.start : span.end] == "Running…"
        for span in first_line.spans
    )


def test_sub_agent_status_line_shows_tool_counts() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching yyyyy",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    cmds = machine.transition(
        events.ToolCallStartEvent(
            session_id=sub_session,
            tool_call_id="tc1",
            tool_name=tools.BASH,
        )
    )
    update = _last_spinner_update(cmds)
    lines = [_line_plain(line) for line in _agent_rows(update)]
    assert lines == [
        "Finder searching yyyyy · test-model · Running… · 0s",
        "Bashing…",
    ]

    cmds = machine.transition(
        events.ToolCallStartEvent(
            session_id=sub_session,
            tool_call_id="tc2",
            tool_name=tools.BASH,
        )
    )
    update = _last_spinner_update(cmds)
    lines = [_line_plain(line) for line in _agent_rows(update)]
    assert lines == [
        "Finder searching yyyyy · test-model · Running… · 0s",
        "Bashing…",
        "Bashing…",
    ]


def test_sub_agent_latest_tool_defers_long_target_truncation_to_renderer() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="reading history",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    long_path = "outside/" + "nested/" * 8 + "history.py"

    machine.transition(
        events.ToolCallEvent(
            session_id="sub-1",
            tool_call_id="read-long",
            tool_name=tools.READ,
            arguments=f'{{"file_path":"{long_path}"}}',
        )
    )
    commands = machine.transition(events.ThinkingStartEvent(session_id="sub-1"))

    assert _line_plain(_agent_rows(_last_spinner_update(commands))[1]) == f"Reading… ./{long_path}"


def test_sub_agent_tool_uses_active_form_until_result() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            sub_agent_state=SubAgentState(
                sub_agent_type="general-purpose",
                sub_agent_desc="updating files",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    running = machine.transition(
        events.ToolCallEvent(
            session_id="sub-1",
            tool_call_id="write-1",
            tool_name=tools.WRITE,
            arguments='{"file_path":"src/output.py","content":"pass"}',
        )
    )
    assert _line_plain(_agent_rows(_last_spinner_update(running))[1]) == "Writing… ./src/output.py"

    completed = machine.transition(
        events.ToolResultEvent(
            session_id="sub-1",
            tool_call_id="write-1",
            tool_name=tools.WRITE,
            result="written",
            status="success",
        )
    )
    assert _line_plain(_agent_rows(_last_spinner_update(completed))[1]) == "Write ./src/output.py ✓"


def test_sub_agent_status_line_shows_completed_tool_count_before_activity() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            parent_session_id="main",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="tracking usage stats",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    for index in range(2):
        call_id = f"read-{index}"
        machine.transition(
            events.ToolCallEvent(
                session_id="sub-1",
                tool_call_id=call_id,
                tool_name=tools.READ,
                arguments='{"file_path":"stats.py"}',
            )
        )
        machine.transition(
            events.ToolResultEvent(
                session_id="sub-1",
                tool_call_id=call_id,
                tool_name=tools.READ,
                result="content",
                status="success",
            )
        )

    machine.transition(events.ThinkingStartEvent(session_id="sub-1"))
    thinking = machine.transition(events.ThinkingDeltaEvent(session_id="sub-1", content="reviewing"))
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(thinking))] == [
        "Finder tracking usage stats · test-model · 2 tools · Thinking… · 0s",
        "Read ./stats.py ✓",
        "Read ./stats.py ✓",
    ]

    machine.transition(events.ThinkingEndEvent(session_id="sub-1"))
    machine.transition(events.AssistantTextStartEvent(session_id="sub-1"))
    commands = machine.transition(events.AssistantTextDeltaEvent(session_id="sub-1", content="result"))

    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(commands))] == [
        "Finder tracking usage stats · test-model · 2 tools · Typing… · 0s",
        "Read ./stats.py ✓",
        "Read ./stats.py ✓",
    ]


def test_sub_agent_shows_up_to_four_latest_tool_activity_lines() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    machine.transition(events.StepStartEvent(session_id="sub-1"))

    last_update: SpinnerUpdate | None = None
    for index in range(4):
        commands = machine.transition(
            events.ToolCallEvent(
                session_id="sub-1",
                tool_call_id=f"read-{index}",
                tool_name=tools.READ,
                arguments=f'{{"file_path":"src/{index}.py"}}',
            )
        )
        last_update = _last_spinner_update(commands)

    assert last_update is not None
    assert [_line_plain(line) for line in _agent_rows(last_update)] == [
        "Finder searching · test-model · 4 tools · Running… · 0s",
        "Reading… ./src/0.py",
        "Reading… ./src/1.py",
        "Reading… ./src/2.py",
        "Reading… ./src/3.py",
    ]


def test_sub_agent_summarizes_earlier_tools_and_keeps_history_across_steps() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    machine.transition(events.StepStartEvent(session_id="sub-1"))

    last_update: SpinnerUpdate | None = None
    for index in range(6):
        commands = machine.transition(
            events.ToolCallEvent(
                session_id="sub-1",
                tool_call_id=f"read-{index}",
                tool_name=tools.READ,
                arguments=f'{{"file_path":"src/{index}.py"}}',
            )
        )
        last_update = _last_spinner_update(commands)

    assert last_update is not None
    assert [_line_plain(line) for line in _agent_rows(last_update)] == [
        "Finder searching · test-model · 6 tools · Running… · 0s",
        "… (more 3 tools)",
        "Reading… ./src/3.py",
        "Reading… ./src/4.py",
        "Reading… ./src/5.py",
    ]

    next_step = machine.transition(events.StepStartEvent(session_id="sub-1"))
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(next_step))] == [
        "Finder searching · test-model · 6 tools · Running… · 0s",
        "… (more 3 tools)",
        "Reading… ./src/3.py",
        "Reading… ./src/4.py",
        "Reading… ./src/5.py",
    ]

    next_tool = machine.transition(
        events.ToolCallEvent(
            session_id="sub-1",
            tool_call_id="next-read",
            tool_name=tools.READ,
            arguments='{"file_path":"src/next.py"}',
        )
    )
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(next_tool))] == [
        "Finder searching · test-model · 7 tools · Running… · 0s",
        "… (more 4 tools)",
        "Reading… ./src/4.py",
        "Reading… ./src/5.py",
        "Reading… ./src/next.py",
    ]


def test_sub_agent_status_tracks_thinking_and_typing_char_counts(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 102.0
    monkeypatch.setattr(machine_module.time, "time", lambda: now)
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="general-purpose",
                sub_agent_desc="compressing context",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
            timestamp=100.0,
        )
    )

    first_step = machine.transition(events.StepStartEvent(session_id=sub_session))
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(first_step))] == [
        "GeneralPurpose compressing context · test-model · Running… · 2s",
        "Initializing…",
    ]

    machine.transition(events.ThinkingStartEvent(session_id=sub_session, timestamp=100.0))
    machine.transition(events.ThinkingDeltaEvent(session_id=sub_session, content="x" * 1234, timestamp=101.0))
    thinking = machine.transition(events.ThinkingDeltaEvent(session_id=sub_session, content=" second", timestamp=102.0))
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(thinking))] == [
        "GeneralPurpose compressing context · test-model · Thinking… · 2s",
        "Initializing…",
    ]

    now = 125.0
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(thinking))] == [
        "GeneralPurpose compressing context · test-model · Thinking… · 25s",
        "Initializing…",
    ]

    ended = machine.transition(events.ThinkingEndEvent(session_id=sub_session, timestamp=120.0))
    assert not any(isinstance(cmd, RenderSubAgentThinking) for cmd in ended)
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(ended))] == [
        "GeneralPurpose compressing context · test-model · Running… · 25s",
        "Initializing…",
    ]

    machine.transition(events.AssistantTextStartEvent(session_id=sub_session))
    typing = machine.transition(events.AssistantTextDeltaEvent(session_id=sub_session, content="y" * 2345))
    typing_update = _last_spinner_update(typing)
    assert [_line_plain(line) for line in _agent_rows(typing_update)] == [
        "GeneralPurpose compressing context · test-model · Typing… · 25s",
        "Initializing…",
    ]
    typing_line = _agent_rows(typing_update)[0].text
    if isinstance(typing_line, DynamicText):
        typing_line = typing_line.snapshot()
    assert isinstance(typing_line, Text)
    assert any(
        span.style == ThemeKey.STATUS_TEXT and typing_line.plain[span.start : span.end] == "Typing…"
        for span in typing_line.spans
    )

    composed = machine.transition(events.AssistantTextEndEvent(session_id=sub_session))
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(composed))] == [
        "GeneralPurpose compressing context · test-model · Running… · 25s",
        "Initializing…",
    ]

    second_step = machine.transition(events.StepStartEvent(session_id=sub_session))
    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(second_step))] == [
        "GeneralPurpose compressing context · test-model · Running… · 25s",
        "Initializing…",
    ]


def test_sub_agent_new_step_clears_interrupted_thinking() -> None:
    machine = DisplayStateMachine()
    sub_session = "sub-1"
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="retrying",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    machine.transition(events.ThinkingStartEvent(session_id=sub_session))
    machine.transition(events.ThinkingDeltaEvent(session_id=sub_session, content="stale thinking"))

    machine.transition(events.StepStartEvent(session_id=sub_session))
    machine.transition(events.AssistantTextStartEvent(session_id=sub_session))
    typing = machine.transition(events.AssistantTextDeltaEvent(session_id=sub_session, content="answer"))

    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(typing))] == [
        "Finder retrying · test-model · Typing… · 0s",
        "Initializing…",
    ]


def test_sub_agent_replay_renders_complete_thinking() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    machine.transition_rebuild(events.TaskStartEvent(session_id="main", model_id="test-model"))
    _spawn_sub_agent(machine, "sub-1", replay=True)
    machine.transition_rebuild(events.ThinkingStartEvent(session_id="sub-1", timestamp=100.0))
    machine.transition_rebuild(events.ThinkingDeltaEvent(session_id="sub-1", content="你好，世界", timestamp=100.0))

    ended = machine.transition_rebuild(events.ThinkingEndEvent(session_id="sub-1", timestamp=100.0))

    rendered = next(cmd for cmd in ended if isinstance(cmd, RenderSubAgentThinking))
    assert rendered.content == "你好，世界"


def test_sub_agent_full_thinking_ignores_summary_metadata() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model", timestamp=100.0))
    _spawn_sub_agent(machine, "sub-1")
    machine.transition(events.ThinkingStartEvent(session_id="sub-1", timestamp=101.0))
    machine.transition(events.ThinkingDeltaEvent(session_id="sub-1", content="reasoning", timestamp=102.0))

    commands = machine.transition(events.ThinkingEndEvent(session_id="sub-1", timestamp=103.0, duration_s=1.5))

    rendered = next(command for command in commands if isinstance(command, RenderSubAgentThinking))
    assert rendered.content == "reasoning"


def test_sub_agent_batch_stays_fixed_until_all_children_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 105.0
    monkeypatch.setattr(machine_module.time, "time", lambda: now)
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model", timestamp=100.0))
    for index, session_id in enumerate(("sub-a", "sub-b")):
        machine.transition(
            events.TaskStartEvent(
                session_id=session_id,
                parent_session_id="main",
                sub_agent_state=SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc=f"task {index}",
                    sub_agent_prompt="prompt",
                    parent_tool_batch_id="response-1",
                    parent_tool_batch_index=index,
                    parent_tool_batch_size=2,
                ),
                model_id="test-model",
                timestamp=100.0 + index,
            )
        )

    machine.transition(
        events.ToolCallEvent(
            session_id="sub-a",
            response_id="child-response",
            tool_call_id="read-1",
            tool_name=tools.READ,
            arguments='{"file_path":"src/a.py","offset":10,"limit":5}',
        )
    )
    machine.transition(
        events.ToolResultEvent(
            session_id="sub-a",
            response_id="child-response",
            tool_call_id="read-1",
            tool_name=tools.READ,
            result="contents",
            status="success",
        )
    )
    machine.transition(
        events.TaskMetadataEvent(
            session_id="sub-a",
            metadata=TaskMetadataItem(main_agent=TaskMetadata(usage=Usage(input_tokens=100, output_tokens=20))),
        )
    )
    first_finished = machine.transition(
        events.TaskFinishEvent(
            session_id="sub-a",
            task_result="## Result\n\n- Found the replay path.\n\nAlso checked the renderer tests.",
            timestamp=105.0,
        )
    )

    assert not any(isinstance(command, RenderSubAgentBatchSummary) for command in first_finished)
    first_status = _last_spinner_update(first_finished)
    assert [_line_plain(line) for line in _agent_rows(first_status)] == [
        "Finder task 0 · test-model · 1 tool ✓ · 5s",
        "Result",
        "Found the replay path.",
        "Also checked the renderer tests.",
        "Finder task 1 · test-model · Running… · 4s",
        "Initializing…",
    ]

    now = 108.0
    second_finished = machine.transition(
        events.TaskFinishEvent(session_id="sub-b", task_result="Second result.", timestamp=108.0)
    )
    batch = next(command for command in second_finished if isinstance(command, RenderSubAgentBatchSummary))
    assert [summary.session_id for summary in batch.summaries] == ["sub-a", "sub-b"]
    assert batch.summaries[0].result_summary == "Result\nFound the replay path.\nAlso checked the renderer tests."
    assert batch.summaries[0].model_id == "test-model"
    assert batch.summaries[0].tool_count == 1
    assert batch.summaries[0].token_count == 120
    assert all(line.session_id not in {"sub-a", "sub-b"} for line in _agent_rows(_last_spinner_update(second_finished)))


def test_stopped_sub_agent_summary_uses_unlabeled_fallback_without_usage() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main"))
    machine.transition(
        events.TaskStartEvent(
            session_id="child",
            parent_session_id="main",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder", sub_agent_desc="Find the panel", sub_agent_prompt=""
            ),
            model_id="model-a",
            model_label="Model A",
            effort="low",
        )
    )
    machine.transition(
        events.FallbackModelConfigWarnEvent(
            session_id="child",
            from_model="model-a",
            to_model="model-b",
            reason="quota exceeded",
            execution_model=SubAgentExecutionModel(model_id="model-b", effort="high"),
        )
    )
    machine.transition(
        events.TaskMetadataEvent(
            session_id="child",
            is_partial=True,
            metadata=TaskMetadataItem(
                main_agent=TaskMetadata(model_name="model-a", model_label="Model A", usage=Usage(input_tokens=120)),
            ),
        )
    )
    finished = machine.transition(events.TaskFinishEvent(session_id="child", task_result="task cancelled"))

    batch = next(command for command in finished if isinstance(command, RenderSubAgentBatchSummary))
    (summary,) = batch.summaries
    assert summary.status == "aborted"
    assert summary.model_id == "model-b"
    assert summary.model_label is None
    assert summary.effort == "high"
    assert summary.token_count == 120


@pytest.mark.parametrize("remaining_activity", ["none", "main", "subagent", "side_question"])
def test_finished_sub_agent_batch_wake_finishes_independently(remaining_activity: str) -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main"))
    starts = [
        events.TaskStartEvent(
            session_id=session_id,
            parent_session_id="main",
            sub_agent_state=SubAgentState(
                sub_agent_type="general-purpose",
                sub_agent_desc=f"task {index}",
                sub_agent_prompt="prompt",
                parent_tool_batch_id="original-batch",
                parent_tool_batch_index=index,
                parent_tool_batch_size=2,
            ),
        )
        for index, session_id in enumerate(("sub-a", "sub-b"))
    ]
    for start in starts:
        machine.transition(start)
    machine.transition(events.TaskFinishEvent(session_id="sub-a", task_result="Original result A"))
    finished = machine.transition(events.TaskFinishEvent(session_id="sub-b", task_result="Original result B"))
    batch = next(command for command in finished if isinstance(command, RenderSubAgentBatchSummary))
    assert [summary.session_id for summary in batch.summaries] == ["sub-a", "sub-b"]

    if remaining_activity != "main":
        machine.transition(events.TaskFinishEvent(session_id="main", task_result="Main task done"))
    if remaining_activity == "subagent":
        machine.transition(starts[1])
    elif remaining_activity == "side_question":
        machine.transition(events.SideQuestionStartEvent(session_id="main", request_id="aside", question="why?"))

    for _ in range(2):
        wake = machine.transition(starts[0])
        assert any(isinstance(command, SpinnerStart) for command in wake)
        assert any(line.session_id == "sub-a" for line in _agent_rows(_last_spinner_update(wake)))
        finished = machine.transition(
            events.TaskFinishEvent(session_id="sub-a", task_result="Background report handled")
        )
        batch = next(command for command in finished if isinstance(command, RenderSubAgentBatchSummary))
        assert [summary.session_id for summary in batch.summaries] == ["sub-a"]
        assert batch.summaries[0].result_summary == "Background report handled"
        assert any(isinstance(command, SpinnerStop) for command in finished) == (remaining_activity == "none")
        if remaining_activity != "none":
            update = _last_spinner_update(finished)
            assert all(line.session_id != "sub-a" for line in _agent_rows(update))
            if remaining_activity == "subagent":
                assert any(line.session_id == "sub-b" for line in _agent_rows(update))
            elif remaining_activity == "side_question":
                assert [_line_plain(line) for line in _agent_rows(update)] == ["Side question: why?"]

    assert starts[0].sub_agent_state is not None
    assert starts[0].sub_agent_state.parent_tool_batch_id == "original-batch"
    assert starts[0].sub_agent_state.parent_tool_batch_size == 2


def test_finished_summary_uses_actual_status_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_module.shutil, "get_terminal_size", lambda fallback: os.terminal_size((120, 11)))
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))

    for index, session_id in enumerate(("sub-a", "sub-b")):
        machine.transition(
            events.TaskStartEvent(
                session_id=session_id,
                parent_session_id="main",
                sub_agent_state=SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc=f"task {index}",
                    sub_agent_prompt="prompt",
                    parent_tool_batch_id="response-1",
                    parent_tool_batch_index=index,
                    parent_tool_batch_size=2,
                ),
                model_id="test-model",
            )
        )

    for tool_index in range(4):
        machine.transition(
            events.ToolCallEvent(
                session_id="sub-b",
                tool_call_id=f"read-{tool_index}",
                tool_name=tools.READ,
                arguments=f'{{"file_path":"src/{tool_index}.py"}}',
            )
        )

    finished = machine.transition(
        events.TaskFinishEvent(
            session_id="sub-a",
            task_result="One\nTwo\nThree\nFour",
        )
    )

    assert [_line_plain(line) for line in _agent_rows(_last_spinner_update(finished))] == [
        "Finder task 0 · test-model ✓ · 0s",
        "One",
        "Two",
        "Three",
        "Finder task 1 · test-model · 4 tools · Running… · 0s",
        "… (more 2 tools)",
        "Reading… ./src/2.py",
        "Reading… ./src/3.py",
    ]


def test_sub_agent_batch_closes_when_sibling_never_spawns() -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-a",
            parent_session_id="main",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="valid child",
                sub_agent_prompt="prompt",
                parent_tool_batch_id="response-1",
                parent_tool_batch_index=0,
                parent_tool_batch_size=2,
            ),
            model_id="test-model",
        )
    )
    first_finished = machine.transition(events.TaskFinishEvent(session_id="sub-a", task_result="done"))
    assert not any(isinstance(command, RenderSubAgentBatchSummary) for command in first_finished)

    failed_sibling = machine.transition(
        events.ToolResultEvent(
            session_id="main",
            response_id="response-1",
            tool_call_id="agent-b",
            tool_name=tools.AGENT,
            result="Unknown Agent type",
            status="error",
        )
    )

    batch = next(command for command in failed_sibling if isinstance(command, RenderSubAgentBatchSummary))
    assert [summary.session_id for summary in batch.summaries] == ["sub-a"]


def test_expanded_mode_keeps_full_thinking_stream_commands() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))

    started = machine.transition(events.ThinkingStartEvent(session_id="main"))
    delta = machine.transition(events.ThinkingDeltaEvent(session_id="main", content="full thought"))
    ended = machine.transition(events.ThinkingEndEvent(session_id="main", duration_s=1.0))

    from klaude_code.tui.commands import AppendThinking, EndThinkingStream, StartThinkingStream

    assert any(isinstance(command, StartThinkingStream) for command in started)
    assert any(isinstance(command, AppendThinking) for command in delta)
    assert any(isinstance(command, EndThinkingStream) for command in ended)
    assert not any(isinstance(command, RenderSubAgentThinking) for command in ended)


def test_main_session_bash_tool_streams_append_only_and_keeps_success_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_module, "BASH_STREAM_DELAY_SEC", 0.0)
    machine = DisplayStateMachine()
    session_id = "main"

    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))

    stream_cmds = machine.transition(
        events.ToolOutputDeltaEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            content="hello\n",
        )
    )
    assert any(isinstance(cmd, AppendBashCommandOutput) for cmd in stream_cmds)
    assert not any(isinstance(cmd, RenderToolResult) for cmd in stream_cmds)

    result_cmds = machine.transition(
        events.ToolResultEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            result="hello",
            status="success",
        )
    )
    assert any(isinstance(cmd, RenderBashCommandEnd) for cmd in result_cmds)
    assert any(isinstance(cmd, RenderCompactToolResult) for cmd in result_cmds)
    assert not any(isinstance(cmd, RenderToolResult) for cmd in result_cmds)


def test_main_session_bash_tool_buffers_before_delay_and_falls_back_to_tool_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_module, "BASH_STREAM_DELAY_SEC", 3.0)
    machine = DisplayStateMachine()
    session_id = "main"

    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    machine.transition(
        events.ToolCallEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            arguments="{}",
            timestamp=100.0,
        )
    )

    stream_cmds = machine.transition(
        events.ToolOutputDeltaEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            content="hello\n",
            timestamp=101.0,
        )
    )
    assert stream_cmds == []

    result_cmds = machine.transition(
        events.ToolResultEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            result="hello",
            status="success",
            timestamp=102.0,
        )
    )
    assert not any(isinstance(cmd, AppendBashCommandOutput) for cmd in result_cmds)
    assert not any(isinstance(cmd, RenderBashCommandEnd) for cmd in result_cmds)
    assert any(isinstance(cmd, RenderCompactToolResult) for cmd in result_cmds)
    assert not any(isinstance(cmd, RenderToolResult) for cmd in result_cmds)


def test_sub_agent_todo_write_result_is_rendered() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="tracking progress",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    cmds = machine.transition(
        events.ToolResultEvent(
            session_id=sub_session,
            tool_call_id="todo-1",
            tool_name=tools.TODO_WRITE,
            result="Todos updated",
            status="success",
            ui_extra=TodoListUIExtra(
                todo_list=TodoUIExtra(
                    todos=[TodoItem(content="Review matches", status="in_progress")],
                    new_completed=[],
                )
            ),
        )
    )

    tool_results = [cmd for cmd in cmds if isinstance(cmd, RenderToolResult)]
    assert len(tool_results) == 1
    assert tool_results[0].event.tool_name == tools.TODO_WRITE
    assert tool_results[0].is_sub_agent_session is True


@pytest.mark.parametrize(("detail", "is_rendered"), [(Detail.COMPACT, False), (Detail.FULL, True)])
def test_sub_agent_generic_tool_result_follows_transcript_detail(detail: Detail, is_rendered: bool) -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(detail)
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    commands = machine.transition(
        events.ToolResultEvent(
            session_id="sub-1",
            tool_call_id="search-1",
            tool_name=tools.WEB_SEARCH,
            result="complete search result",
            status="success",
        )
    )

    results = [command for command in commands if isinstance(command, RenderToolResult)]
    assert bool(results) is is_rendered
    if results:
        assert results[0].is_sub_agent_session is True


def test_main_session_bash_tool_flushes_buffer_after_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_module, "BASH_STREAM_DELAY_SEC", 3.0)
    machine = DisplayStateMachine()
    session_id = "main"

    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    machine.transition(
        events.ToolCallEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            arguments="{}",
            timestamp=100.0,
        )
    )

    machine.transition(
        events.ToolOutputDeltaEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            content="hello\n",
            timestamp=101.0,
        )
    )
    stream_cmds = machine.transition(
        events.ToolOutputDeltaEvent(
            session_id=session_id,
            tool_call_id="bash-1",
            tool_name=tools.BASH,
            content="world\n",
            timestamp=103.5,
        )
    )
    bash_chunks = [cmd.event.content for cmd in stream_cmds if isinstance(cmd, AppendBashCommandOutput)]
    assert bash_chunks == ["hello\n", "world\n"]


def test_bash_mode_end_emits_final_tool_result_from_streamed_output() -> None:
    machine = DisplayStateMachine()
    session_id = "main"

    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    machine.transition(events.BashCommandStartEvent(session_id=session_id, command="echo hi"))
    machine.transition(events.BashCommandOutputDeltaEvent(session_id=session_id, content="hello\n"))

    end_cmds = machine.transition(events.BashCommandEndEvent(session_id=session_id, exit_code=0, cancelled=False))

    assert any(isinstance(cmd, RenderBashCommandEnd) for cmd in end_cmds)
    tool_results = [cmd for cmd in end_cmds if isinstance(cmd, RenderToolResult)]
    assert len(tool_results) == 1
    assert tool_results[0].event.tool_name == tools.BASH
    assert tool_results[0].event.result == "hello"
    assert tool_results[0].event.status == "success"
    assert not any(isinstance(cmd, PrintBlankLine) for cmd in end_cmds)


def test_bash_mode_end_includes_nonzero_exit_message_in_final_tool_result() -> None:
    machine = DisplayStateMachine()
    session_id = "main"

    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    machine.transition(events.BashCommandStartEvent(session_id=session_id, command="false"))

    end_cmds = machine.transition(events.BashCommandEndEvent(session_id=session_id, exit_code=2, cancelled=False))

    tool_results = [cmd for cmd in end_cmds if isinstance(cmd, RenderToolResult)]
    assert len(tool_results) == 1
    assert tool_results[0].event.result == "Command exited with code 2"
    assert tool_results[0].event.status == "success"


def test_sub_agent_bash_tool_output_delta_is_ignored() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching yyyyy",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    cmds = machine.transition(
        events.ToolOutputDeltaEvent(
            session_id=sub_session,
            tool_call_id="bash-sub-1",
            tool_name=tools.BASH,
            content="hello\n",
        )
    )

    assert cmds == []


def test_sub_agent_status_lines_cap_with_more_indicator(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_module.shutil, "get_terminal_size", lambda fallback: os.terminal_size((120, 10)))
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)
    machine = DisplayStateMachine()
    main_session = "main"
    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))

    last_update: SpinnerUpdate | None = None
    for idx in range(7):
        cmds = machine.transition(
            events.TaskStartEvent(
                session_id=f"sub-{idx}",
                sub_agent_state=SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc=f"searching {idx}",
                    sub_agent_prompt="prompt",
                ),
                model_id="test-model",
            )
        )
        last_update = _last_spinner_update(cmds)

    assert last_update is not None
    lines = [_line_plain(line) for line in _agent_rows(last_update)]
    assert lines == [
        "Finder searching 0 · test-model · Running… · 0s",
        "Initializing…",
        "Finder searching 1 · test-model · Running… · 0s",
        "Initializing…",
        "Finder searching 2 · test-model · Running… · 0s",
        "Initializing…",
        "… 4 more agents",
    ]

    monkeypatch.setattr(machine_module.shutil, "get_terminal_size", lambda fallback: os.terminal_size((120, 6)))
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)
    short_terminal = machine.transition(events.ThinkingStartEvent(session_id="sub-0"))
    short_update = _last_spinner_update(short_terminal)
    assert [_line_plain(line) for line in _agent_rows(short_update)] == [
        "Finder searching 0 · test-model · Thinking… · 0s",
        "Initializing…",
        "… 6 more agents",
    ]


def test_sub_agent_status_reduces_to_three_tool_lines_to_keep_nine_agents_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(machine_module.shutil, "get_terminal_size", lambda fallback: os.terminal_size((120, 50)))
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))

    last_update: SpinnerUpdate | None = None
    for agent_index in range(9):
        session_id = f"sub-{agent_index}"
        machine.transition(
            events.TaskStartEvent(
                session_id=session_id,
                sub_agent_state=SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc=f"searching {agent_index}",
                    sub_agent_prompt="prompt",
                ),
                model_id="test-model",
            )
        )
        for tool_index in range(4):
            commands = machine.transition(
                events.ToolCallEvent(
                    session_id=session_id,
                    tool_call_id=f"read-{agent_index}-{tool_index}",
                    tool_name=tools.READ,
                    arguments=f'{{"file_path":"src/{agent_index}-{tool_index}.py"}}',
                )
            )
            last_update = _last_spinner_update(commands)

    assert last_update is not None
    lines = [_line_plain(line) for line in _agent_rows(last_update)]
    assert len(lines) == 36
    for agent_index in range(9):
        start = agent_index * 4
        assert lines[start : start + 4] == [
            f"Finder searching {agent_index} · test-model · 4 tools · Running… · 0s",
            "… (more 2 tools)",
            f"Reading… ./src/{agent_index}-2.py",
            f"Reading… ./src/{agent_index}-3.py",
        ]


@pytest.mark.parametrize(
    ("terminal_height", "expected_activity_lines"),
    [
        (15, ["… (more 2 tools)", "Reading… ./src/0-2.py", "Reading… ./src/0-3.py"]),
        (12, ["… (more 3 tools)", "Reading… ./src/0-3.py"]),
    ],
)
def test_sub_agent_status_dynamically_reduces_tool_line_budget(
    monkeypatch: pytest.MonkeyPatch,
    terminal_height: int,
    expected_activity_lines: list[str],
) -> None:
    monkeypatch.setattr(
        machine_module.shutil,
        "get_terminal_size",
        lambda fallback: os.terminal_size((120, terminal_height)),
    )
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))

    last_update: SpinnerUpdate | None = None
    for agent_index in range(3):
        session_id = f"sub-{agent_index}"
        machine.transition(
            events.TaskStartEvent(
                session_id=session_id,
                sub_agent_state=SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc=f"searching {agent_index}",
                    sub_agent_prompt="prompt",
                ),
                model_id="test-model",
            )
        )
        for tool_index in range(4):
            commands = machine.transition(
                events.ToolCallEvent(
                    session_id=session_id,
                    tool_call_id=f"read-{agent_index}-{tool_index}",
                    tool_name=tools.READ,
                    arguments=f'{{"file_path":"src/{agent_index}-{tool_index}.py"}}',
                )
            )
            last_update = _last_spinner_update(commands)

    assert last_update is not None
    lines = [_line_plain(line) for line in _agent_rows(last_update)]
    group_size = 1 + len(expected_activity_lines)
    assert len(lines) == group_size * 3
    assert lines[1:group_size] == expected_activity_lines


def test_sub_agent_finish_removes_its_status_rows() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    start_cmds = machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    start_update = _last_spinner_update(start_cmds)
    assert any(line.session_id == sub_session for line in _agent_rows(start_update))

    finish_cmds = machine.transition(
        events.TaskFinishEvent(
            session_id=sub_session,
            task_result="done",
        )
    )
    finish_update = _last_spinner_update(finish_cmds)
    assert all(line.session_id != sub_session for line in _agent_rows(finish_update))


def test_sub_agent_finish_emits_unscoped_blank_line_after_result() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    finish_cmds = machine.transition(
        events.TaskFinishEvent(
            session_id=sub_session,
            task_result="done",
        )
    )

    render_task_finish_index = next(i for i, cmd in enumerate(finish_cmds) if isinstance(cmd, RenderTaskFinish))
    print_blank_line = next(cmd for cmd in finish_cmds if isinstance(cmd, PrintBlankLine))
    print_blank_line_index = finish_cmds.index(print_blank_line)

    assert print_blank_line_index > render_task_finish_index
    assert print_blank_line.session_id is None


def test_nested_sub_agent_finish_emits_parent_scoped_blank_line() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    main_session = "main"
    parent_session = "sub-parent"
    child_session = "sub-child"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=parent_session,
            parent_session_id=main_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="general-purpose",
                sub_agent_desc="parent",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    machine.transition(
        events.TaskStartEvent(
            session_id=child_session,
            parent_session_id=parent_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="child",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    finish_cmds = machine.transition(events.TaskFinishEvent(session_id=child_session, task_result="done"))
    print_blank_line = next(cmd for cmd in finish_cmds if isinstance(cmd, PrintBlankLine))

    assert print_blank_line.session_id == parent_session


def test_main_agent_tool_call_shows_spawning_task_before_sub_agent_starts() -> None:
    machine = DisplayStateMachine()
    main_session = "main"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    cmds = machine.transition(
        events.ToolCallStartEvent(
            session_id=main_session,
            tool_call_id="tc-task-1",
            tool_name=tools.AGENT,
        )
    )
    update = _last_spinner_update(cmds)
    assert len(_agent_rows(update)) == 1
    assert _line_plain(_agent_rows(update)[0]).startswith("Running Task")


@pytest.mark.parametrize(
    ("tool_name", "active_form"),
    [
        (tools.READ, "Reading"),
        (tools.EDIT, "Editing"),
        (tools.WRITE, "Writing"),
        (tools.APPLY_PATCH, "Patching"),
    ],
)
def test_main_file_tool_call_shows_active_form_while_arguments_stream(tool_name: str, active_form: str) -> None:
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))

    commands = machine.transition(
        events.ToolCallStartEvent(
            session_id="main",
            tool_call_id="file-tool-1",
            tool_name=tool_name,
        )
    )

    update = _last_spinner_update(commands)
    assert _line_plain(_agent_rows(update)[0]).startswith(active_form)


def test_main_bash_tool_call_adds_blank_line_before_stream_starts() -> None:
    machine = DisplayStateMachine()
    main_session = "main"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    cmds = machine.transition(
        events.ToolCallStartEvent(
            session_id=main_session,
            tool_call_id="tc-bash-1",
            tool_name=tools.BASH,
        )
    )

    update = _last_spinner_update(cmds)
    assert len(_agent_rows(update)) == 1
    assert _line_plain(_agent_rows(update)[0]).startswith("Bashing")


def test_main_bash_compact_status_shows_description_and_raw_first_command_line() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    description = "运行测试"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.ToolCallStartEvent(
            session_id=main_session,
            tool_call_id="tc-bash-1",
            tool_name=tools.BASH,
        )
    )
    commands = machine.transition(
        events.ToolCallEvent(
            session_id=main_session,
            tool_call_id="tc-bash-1",
            tool_name=tools.BASH,
            arguments=f'{{"command":"pnpm test --runInBand\\npnpm lint","description":"{description}"}}',
        )
    )

    update = _last_spinner_update(commands)
    status = _agent_rows(update)[0].text
    assert isinstance(status, Text)
    assert status.plain.rstrip("…") == "Bash 运行测试 pnpm test --runInBand"
    assert any(
        span.style == ThemeKey.BASH_TOOL_DESCRIPTION and status.plain[span.start : span.end] == "运行测试"
        for span in status.spans
    )
    assert any(
        span.style == ThemeKey.BASH_ARGUMENT and status.plain[span.start : span.end] == "pnpm test --runInBand"
        for span in status.spans
    )

    result_commands = machine.transition(
        events.ToolResultEvent(
            session_id=main_session,
            tool_call_id="tc-bash-1",
            tool_name=tools.BASH,
            result="done",
            status="success",
            ui_extra=BashUIExtra(exit_code=0),
        )
    )
    compact = next(command for command in result_commands if isinstance(command, RenderCompactToolResult))
    assert compact.arguments == (f'{{"command":"pnpm test --runInBand\\npnpm lint","description":"{description}"}}')
    assert not any(isinstance(command, RenderToolResult) for command in result_commands)


def test_main_bash_status_marks_unstarted_calls_as_pending_once_execution_begins() -> None:
    machine = DisplayStateMachine()
    main_session = "main"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    commands = []
    for index in range(3):
        commands = machine.transition(
            events.ToolCallStartEvent(
                session_id=main_session,
                tool_call_id=f"tc-bash-{index}",
                tool_name=tools.BASH,
            )
        )

    streaming_update = _last_spinner_update(commands)
    assert _line_plain(streaming_update.status_lines[0]).startswith("Bashing x 3")

    commands = machine.transition(
        events.ToolCallEvent(
            session_id=main_session,
            tool_call_id="tc-bash-0",
            tool_name=tools.BASH,
            arguments='{"command":"make test","description":"运行完整测试"}',
        )
    )

    running_update = _last_spinner_update(commands)
    running_status = _line_plain(running_update.status_lines[0])
    assert running_status.startswith("Bash 运行完整测试 make test · 2 pending")
    assert "Bashing" not in running_status


def test_main_session_composing_keeps_sub_agent_activity_priority() -> None:
    machine = DisplayStateMachine()
    main_session = "main"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.ToolCallStartEvent(
            session_id=main_session,
            tool_call_id="tc-task-1",
            tool_name=tools.AGENT,
        )
    )

    cmds = machine.transition(events.AssistantTextStartEvent(session_id=main_session, response_id="r1"))
    update = _last_spinner_update(cmds)

    assert len(_agent_rows(update)) == 1
    assert _line_plain(_agent_rows(update)[0]).startswith("Running Task")
    assert "Typing" not in _line_plain(_agent_rows(update)[0])


def test_root_interrupt_preserves_background_sub_agent_status_lines() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    machine.transition(events.InterruptEvent(session_id=main_session))

    restart_cmds = machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    update = _last_spinner_update(restart_cmds)

    assert _agent_rows(update)[0].session_id == sub_session
    assert "searching" in _line_plain(_agent_rows(update)[0])


def test_sub_agent_non_retry_error_clears_status_lines() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )

    cmds = machine.transition(
        events.ErrorEvent(
            session_id=sub_session,
            error_message="sub-agent failed",
            can_retry=False,
        )
    )
    update = _last_spinner_update(cmds)

    assert len(_agent_rows(update)) == 1
    assert _agent_rows(update)[0].session_id is None
    assert "Finder" not in _line_plain(_agent_rows(update)[0])


def test_sub_agent_non_retry_error_flushes_full_thinking() -> None:
    machine = DisplayStateMachine()
    machine.set_transcript_detail(Detail.FULL)
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    _spawn_sub_agent(machine, "sub-1")
    machine.transition(events.ThinkingStartEvent(session_id="sub-1"))
    machine.transition(events.ThinkingDeltaEvent(session_id="sub-1", content="reasoning before failure"))

    commands = machine.transition(
        events.ErrorEvent(
            session_id="sub-1",
            error_message="sub-agent failed",
            can_retry=False,
        )
    )

    rendered = next(command for command in commands if isinstance(command, RenderSubAgentThinking))
    assert rendered.content == "reasoning before failure"
    assert machine._sessions["sub-1"].thinking_content == []


def test_failed_agent_tool_result_clears_sub_agent_status_line() -> None:
    machine = DisplayStateMachine()
    main_session = "main"
    sub_session = "sub-1"

    machine.transition(events.TaskStartEvent(session_id=main_session, model_id="test-model"))
    machine.transition(
        events.TaskStartEvent(
            session_id=sub_session,
            sub_agent_state=SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="searching",
                sub_agent_prompt="prompt",
            ),
            model_id="test-model",
        )
    )
    machine.transition(
        events.ToolCallStartEvent(
            session_id=main_session,
            tool_call_id="tc-agent-1",
            tool_name=tools.AGENT,
        )
    )

    cmds = machine.transition(
        events.ToolResultEvent(
            session_id=main_session,
            tool_call_id="tc-agent-1",
            tool_name=tools.AGENT,
            result="Failed to run sub-agent",
            status="error",
            ui_extra=SessionIdUIExtra(session_id=sub_session),
        )
    )
    update = _last_spinner_update(cmds)

    assert len(_agent_rows(update)) == 1
    assert _agent_rows(update)[0].session_id is None
    assert "Finder" not in _line_plain(_agent_rows(update)[0])


def test_main_session_tokens_accumulate_across_task_boundaries() -> None:
    machine = DisplayStateMachine()
    session_id = "main"

    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    usage_cmds = machine.transition(
        events.UsageEvent(
            session_id=session_id,
            usage=Usage(
                input_tokens=30_000,
                cached_tokens=20_000,
                output_tokens=12_000,
                reasoning_tokens=2_000,
                input_cost=0.001,
                output_cost=0.002,
                cache_read_cost=0.0005,
            ),
        )
    )
    first_update = _last_spinner_update(usage_cmds)
    assert first_update.right_text is not None
    assert "in 10k · cache 20k · out 10k · thought 2k" in _right_plain(first_update)
    assert "cost $0.0035" in _right_plain(first_update)

    machine.transition(
        events.TaskFinishEvent(
            session_id=session_id,
            task_result="done",
        )
    )

    restart_cmds = machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    restart_update = _last_spinner_update(restart_cmds)
    assert restart_update.right_text is not None
    assert "in 10k · cache 20k · out 10k · thought 2k" in _right_plain(restart_update)
    assert "cost $0.0035" in _right_plain(restart_update)

    usage_cmds = machine.transition(
        events.UsageEvent(
            session_id=session_id,
            usage=Usage(
                input_tokens=11_000,
                cached_tokens=1_000,
                output_tokens=7_000,
                reasoning_tokens=2_000,
                input_cost=0.0003,
                output_cost=0.0007,
                cache_read_cost=0.0001,
            ),
        )
    )
    second_update = _last_spinner_update(usage_cmds)
    assert second_update.right_text is not None
    assert "in 20k · cache 21k · out 15k · thought 4k" in _right_plain(second_update)
    assert "cost $0.0046" in _right_plain(second_update)


@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
def test_status_cost_includes_sub_agents_without_changing_main_tokens(detail: Detail) -> None:
    machine = DisplayStateMachine(detail=TranscriptDetail(detail))
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    machine.transition(
        events.UsageEvent(session_id="main", usage=Usage(input_tokens=100, output_tokens=20, input_cost=0.1))
    )
    metadata = TaskMetadataItem(
        main_agent=TaskMetadata(usage=Usage(input_cost=0.1)),
        sub_agent_task_metadata=[
            TaskMetadata(usage=Usage(input_tokens=900, input_cost=0.2)),
            TaskMetadata(usage=Usage(currency="CNY", output_cost=0.3)),
        ],
    )
    event = events.TaskMetadataEvent(session_id="main", metadata=metadata)
    for _ in range(2):
        machine.transition(event)
        update = _last_spinner_update(machine.transition(events.UsageEvent(session_id="main", usage=Usage())))
        assert "in 100 · out 20" in _right_plain(update)
        assert "cost $0.3000 ¥0.3000" in _right_plain(update)
        assert isinstance(update.right_text, ResponsiveDynamicText)
        assert "$0.3000 ¥0.3000" in update.right_text.render(narrow=True).plain

    machine.transition(events.TaskFinishEvent(session_id="main", task_result="done"))
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    update = _last_spinner_update(
        machine.transition(
            events.TaskMetadataEvent(
                session_id="main",
                metadata=TaskMetadataItem(sub_agent_task_metadata=[TaskMetadata(usage=Usage(input_cost=0.4))]),
            )
        )
    )
    assert "cost $0.7000 ¥0.3000" in _right_plain(update)


@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
def test_status_cost_deduplicates_background_snapshot_and_metadata(detail: Detail) -> None:
    from klaude_code.protocol.background_task import BackgroundTaskResult, BackgroundTaskSnapshot, TaskReference

    machine = DisplayStateMachine(detail=TranscriptDetail(detail))
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    child_metadata = TaskMetadata(usage=Usage(input_cost=0.2))
    snapshot = events.BackgroundTasksUpdatedEvent(
        session_id="main",
        tasks=[
            BackgroundTaskSnapshot(
                ref=TaskReference(
                    kind="agent", owner_session_id="main", task_id="task-1", run_id="run-1", session_id="child"
                ),
                status="completed",
                started_at=1.0,
                ended_at=2.0,
                result=BackgroundTaskResult(text="done", metadata=child_metadata),
                delivery_id="delivery-1",
            )
        ],
    )
    persisted = events.TaskMetadataEvent(
        session_id="main",
        metadata=TaskMetadataItem(background_task_id="task-1", sub_agent_task_metadata=[child_metadata]),
    )
    for event in (snapshot, persisted, snapshot, persisted):
        machine.transition(event)
        update = _last_spinner_update(machine.transition(events.UsageEvent(session_id="main", usage=Usage())))
        assert "cost $0.2000" in _right_plain(update)


def test_spinner_update_separates_elapsed_interrupt_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(machine_module, "current_elapsed_text", lambda: "1m51s")

    machine = DisplayStateMachine()
    session_id = "main"
    machine.transition(events.TaskStartEvent(session_id=session_id, model_id="test-model"))
    cmds = machine.transition(
        events.UsageEvent(
            session_id=session_id,
            usage=Usage(
                input_tokens=30_000,
                cached_tokens=20_000,
                output_tokens=12_000,
                reasoning_tokens=2_000,
                input_cost=0.001,
                output_cost=0.002,
                cache_read_cost=0.0005,
            ),
        )
    )

    update = _last_spinner_update(cmds)
    metadata = _right_plain(update)

    assert "in 10k · cache 20k · out 10k · thought 2k" in metadata
    assert "1m51s" not in metadata
    assert "esc to interrupt" not in metadata
    assert isinstance(update.separator_text, DynamicSeparatorText)
    assert update.separator_text.render() == "1m51s · esc to interrupt"


def _spawn_sub_agent(machine: DisplayStateMachine, session_id: str, *, replay: bool = False) -> None:
    start = events.TaskStartEvent(
        session_id=session_id,
        sub_agent_state=SubAgentState(
            sub_agent_type="general-purpose",
            sub_agent_desc="do research",
            sub_agent_prompt="prompt",
        ),
        parent_session_id="main",
    )
    if replay:
        machine.transition_rebuild(start)
    else:
        machine.transition(start)


def test_compact_mode_keeps_thinking_out_of_the_transcript_entirely() -> None:
    """Compact mode reports thinking on the status line and the prompt preview, never in scrollback."""
    from klaude_code.tui.commands import AppendThinking, EndThinkingStream, StartThinkingStream

    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    _spawn_sub_agent(machine, "sub-1")

    # The main agent's stream commands drive the prompt-owned live preview, which
    # never reaches scrollback; a sub-agent gets no thinking commands at all.
    stream_commands = (StartThinkingStream, AppendThinking, EndThinkingStream)
    for session_id in ("main", "sub-1"):
        started = machine.transition(events.ThinkingStartEvent(session_id=session_id, timestamp=100.0))
        delta = machine.transition(
            events.ThinkingDeltaEvent(session_id=session_id, content="deep thoughts ", timestamp=101.0)
        )
        ended = machine.transition(events.ThinkingEndEvent(session_id=session_id, timestamp=102.0, duration_s=2.0))
        commands = (*started, *delta, *ended)

        for command in commands:
            assert not isinstance(command, RenderSubAgentThinking), (session_id, command)
        if session_id == "main":
            assert [type(cmd) for cmd in commands if isinstance(cmd, stream_commands)] == list(stream_commands)
        else:
            for command in commands:
                assert not isinstance(command, stream_commands), (session_id, command)

    # The char count still feeds the status line, so it is tracked even unrendered.
    machine.transition(events.ThinkingStartEvent(session_id="sub-1", timestamp=103.0))
    machine.transition(events.ThinkingDeltaEvent(session_id="sub-1", content="more", timestamp=103.0))
    assert machine._sessions["sub-1"].thinking_char_count == len("more")
    assert machine._sessions["sub-1"].thinking_content == []


def test_terminal_lines_lookup_is_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    import shutil

    calls = 0
    real_get_terminal_size = shutil.get_terminal_size

    def _counting_get_terminal_size(fallback: tuple[int, int] = (80, 24)) -> os.terminal_size:
        nonlocal calls
        calls += 1
        return real_get_terminal_size(fallback)

    monkeypatch.setattr(machine_module.shutil, "get_terminal_size", _counting_get_terminal_size)
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)

    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    _spawn_sub_agent(machine, "sub-1")

    machine._sub_agent_status_lines()
    machine._sub_agent_status_lines()

    assert calls == 1


def test_terminal_lines_cache_expires_after_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    import os
    import time

    monkeypatch.setattr(
        machine_module.shutil,
        "get_terminal_size",
        lambda fallback=(80, 24): os.terminal_size((120, 42)),
    )
    # A cache entry older than the TTL must be refreshed...
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", (time.monotonic() - 10.0, 7))
    assert machine_module._terminal_lines() == 42
    # ...while a fresh entry is reused as-is.
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", (time.monotonic(), 7))
    assert machine_module._terminal_lines() == 7


def test_sub_agent_status_tool_rows_use_tool_icons_and_keep_grid_alignment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from klaude_code.tui.components.tools import MARK_BASH, MARK_EDIT, MARK_GENERIC, MARK_READ, MARK_WRITE
    from klaude_code.tui.input.prompt_status_bar import PromptStatusLine
    from klaude_code.tui.layout import INDENT_STEP, L2_MARK_INDENT
    from klaude_code.tui.renderer import TUICommandRenderer

    monkeypatch.setattr(machine_module.shutil, "get_terminal_size", lambda fallback: os.terminal_size((120, 40)))
    monkeypatch.setattr(machine_module, "_terminal_lines_cache", None)
    machine = DisplayStateMachine()
    machine.transition(events.TaskStartEvent(session_id="main", model_id="test-model"))
    init_cmds = machine.transition(
        events.TaskStartEvent(
            session_id="sub-1",
            sub_agent_state=SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="p"),
            model_id="test-model",
        )
    )
    init_rows = _agent_rows(_last_spinner_update(init_cmds))
    assert init_rows[1].continuation_mark is None

    last_cmds: list[RenderCommand] = []
    for call_id, name, args in (
        ("c1", tools.READ, '{"file_path": "src/a.py"}'),
        ("c2", tools.BASH, '{"command": "pytest -q"}'),
        ("c3", tools.EDIT, '{"file_path": "src/b.py"}'),
        ("c4", "CustomTool", '{"query": "demo"}'),
    ):
        last_cmds = machine.transition(
            events.ToolCallEvent(session_id="sub-1", tool_call_id=call_id, tool_name=name, arguments=args)
        )
    assert [row.continuation_mark for row in _agent_rows(_last_spinner_update(last_cmds))[1:]] == [
        MARK_READ,
        MARK_BASH,
        MARK_EDIT,
        MARK_GENERIC,
    ]

    # Adding a 5th tool triggers the hidden-tools summary row (keeps ↳) above the latest 3 tool rows.
    last_cmds = machine.transition(
        events.ToolCallEvent(
            session_id="sub-1", tool_call_id="c5", tool_name=tools.WRITE, arguments='{"file_path": "src/c.py"}'
        )
    )
    update = _last_spinner_update(last_cmds)
    rows = _agent_rows(update)
    assert [row.continuation_mark for row in rows[1:]] == [None, MARK_EDIT, MARK_GENERIC, MARK_WRITE]

    # Verify renderer places each tool icon at Col 4 (L2_MARK_INDENT) and content at Col 6.
    import io

    from rich.console import Console

    from klaude_code.tui.components.rich.theme import get_theme

    emitted: list[tuple[PromptStatusLine, ...]] = []
    renderer = TUICommandRenderer(status_sink=lambda lines, _sep: emitted.append(lines))
    renderer.console = Console(file=io.StringIO(), width=120, force_terminal=True, theme=get_theme().app_theme)
    renderer.register_session(
        "sub-1",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="searching", sub_agent_prompt="prompt"),
    )
    renderer.set_progress_ui_suspended(True)
    renderer.spinner_start()
    renderer.spinner_update(status_lines=update.status_lines)
    assert emitted
    rendered_rows = [line.text for line in emitted[-1] if line.text.startswith("    ")]
    assert rendered_rows[0].startswith("    ↳ … (more 2 tools)")
    assert rendered_rows[1].startswith(f"    {MARK_EDIT} ")
    assert rendered_rows[2].startswith(f"    {MARK_GENERIC} ")
    assert rendered_rows[3].startswith(f"    {MARK_WRITE} ")
    content_col = L2_MARK_INDENT + INDENT_STEP
    for row in rendered_rows:
        assert len(row) - len(row.lstrip(" ")) == L2_MARK_INDENT
        assert row[content_col - 1] == " " and row[content_col] != " "
