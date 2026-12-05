# pyright: reportPrivateUsage=false

import asyncio
import io
import json
from pathlib import Path
from typing import cast

import pytest
from rich.console import Console, RenderableType
from rich.text import Text

from klaude_code.protocol import events, tools
from klaude_code.tui.transcript_detail import Detail, TranscriptDetail


def _renderer_console(renderer: object) -> Console:
    from klaude_code.tui.renderer import TUICommandRenderer

    assert isinstance(renderer, TUICommandRenderer)
    output = io.StringIO()
    console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    console.push_theme(renderer.themes.markdown_theme)
    renderer.console = console
    return console


def _console_output(console: Console) -> str:
    """Read back what a `_renderer_console` console has written."""
    return cast(io.StringIO, console.file).getvalue()


def _make_stream_recorder():
    lines_only: list[tuple[str, ...]] = []
    full: list[tuple[tuple[str, ...], bool]] = []

    def _sink(
        lines: tuple[str, ...],
        end_of_stream: bool,
        _style_class: str = "class:tool.result",
    ) -> None:
        lines_only.append(lines)
        full.append((lines, end_of_stream))

    return lines_only, full, _sink


def test_stream_renderable_updates_prompt_stream_sink() -> None:
    from klaude_code.tui.renderer import TUICommandRenderer

    stream_updates, full_updates, sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=sink)
    _renderer_console(renderer)

    renderer.set_stream_renderable(Text("live stream"))

    assert renderer._stream_renderable is not None
    assert stream_updates[-1] == ("live stream",)
    assert full_updates[-1] == (("live stream",), False)


def test_stream_renderable_clear_does_not_wait_for_scrollback() -> None:
    """Bottom alignment makes stream release independent of transcript growth."""
    from klaude_code.tui.renderer import TUICommandRenderer

    stream_updates, full_updates, sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=sink)
    _renderer_console(renderer)

    renderer.set_stream_renderable(Text("live stream"))
    renderer.set_stream_renderable(None)

    assert renderer._stream_renderable is None
    assert full_updates[-1] == ((), True)

    renderer.print("tool result line")

    assert stream_updates[-1] == ()
    assert full_updates[-1] == ((), True)


def test_new_stream_follows_end_before_new_lines() -> None:
    from klaude_code.tui.renderer import TUICommandRenderer

    _stream_updates, full_updates, sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=sink)
    _renderer_console(renderer)

    renderer.set_stream_renderable(Text("first stream"))
    renderer.set_stream_renderable(None)
    renderer.set_stream_renderable(Text("second stream"))

    assert full_updates[-2] == ((), True)
    assert full_updates[-1] == (("second stream",), False)


def test_prompt_separator_text_can_be_sent_without_status_lines() -> None:
    from klaude_code.tui.renderer import TUICommandRenderer

    status_updates: list[tuple[tuple[object, ...], str | None]] = []

    def _record_status(lines: tuple[object, ...], separator_text: str | None) -> None:
        status_updates.append((lines, separator_text))

    renderer = TUICommandRenderer(status_sink=_record_status)

    renderer._emit_prompt_status((), "12s · esc to interrupt")

    assert status_updates[-1] == ((), "12s · esc to interrupt")


def test_spinner_stop_clears_prompt_separator_text() -> None:
    from klaude_code.tui.renderer import TUICommandRenderer

    status_updates: list[tuple[tuple[object, ...], str | None]] = []

    def _record_status(lines: tuple[object, ...], separator_text: str | None) -> None:
        status_updates.append((lines, separator_text))

    renderer = TUICommandRenderer(status_sink=_record_status)

    renderer.spinner_update(separator_text="12s · esc to interrupt")
    renderer.spinner_stop()

    assert status_updates[-1] == ((), None)


def test_spinner_stop_keeps_prompt_metadata_footer() -> None:
    from rich.text import Text

    from klaude_code.tui.commands import PromptStatusLine
    from klaude_code.tui.renderer import TUICommandRenderer

    status_updates: list[tuple[tuple[PromptStatusLine, ...], str | None]] = []

    def _record_status(lines: tuple[PromptStatusLine, ...], separator_text: str | None) -> None:
        status_updates.append((lines, separator_text))

    renderer = TUICommandRenderer(status_sink=_record_status)
    _renderer_console(renderer)

    renderer.spinner_update(metadata_text=Text("in 82.3k · cache 633.3k (99%) · cost $0.7971"))
    renderer.spinner_stop()

    lines, separator_text = status_updates[-1]
    assert [(line.text, line.kind) for line in lines] == [("in 82.3k · cache 633.3k (99%) · cost $0.7971", "metadata")]
    assert separator_text is None


def test_sub_agent_status_sink_preserves_identity_color() -> None:
    from klaude_code.protocol.models import SubAgentState
    from klaude_code.tui.commands import PromptStatusLine, SpinnerStatusLine
    from klaude_code.tui.components.rich.theme import ThemeKey
    from klaude_code.tui.renderer import TUICommandRenderer

    status_updates: list[tuple[tuple[PromptStatusLine, ...], str | None]] = []
    renderer = TUICommandRenderer(status_sink=lambda lines, separator: status_updates.append((lines, separator)))
    _renderer_console(renderer)
    renderer.register_session(
        "child",
        SubAgentState(
            sub_agent_type="finder",
            sub_agent_desc="inspect status",
            sub_agent_prompt="prompt",
        ),
    )
    renderer.set_progress_ui_suspended(True)
    renderer.spinner_start()
    status = Text()
    status.append("Finder", style=ThemeKey.STATUS_TEXT_BOLD)
    status.append(": ", style=ThemeKey.STATUS_TEXT)
    description_start = len(status)
    status.append("inspect status", style=ThemeKey.STATUS_TEXT)
    status.stylize("italic", description_start, len(status))
    status.append(" ")
    status.append("✓", style=ThemeKey.METADATA_GREEN)
    status.append(" · 2s", style=ThemeKey.STATUS_HINT)
    renderer.spinner_update(
        status_lines=(
            SpinnerStatusLine(
                text=status,
                session_id="child",
                sub_agent_animated=False,
            ),
            SpinnerStatusLine(
                text=Text("Found the issue…"),
                session_id="child",
                sub_agent_continuation=True,
            ),
        )
    )

    line, result_line = status_updates[-1][0]
    assert line.text == "  ● Finder: inspect status ✓ · 2s"
    assert line.fragments
    assert line.show_spinner is False
    assert "".join(text for _, text in line.fragments) == line.text
    assert line.inline_spinner is False
    assert line.fragments[0][0].startswith("fg:#")
    title_style = next(style for style, text in line.fragments if "Finder" in text)
    colon_style = next(style for style, text in line.fragments if ": " in text)
    description_style = next(style for style, text in line.fragments if "inspect status" in text)
    assert "bold" in title_style
    assert "bold" not in colon_style
    assert "italic" not in colon_style
    assert "bold" not in description_style
    assert "italic" in description_style
    success_index = next(index for index, (_, text) in enumerate(line.fragments) if "✓" in text)
    success_style = line.fragments[success_index][0]
    assert success_style.startswith("fg:#")
    assert "bold" not in success_style
    assert "reverse" not in success_style
    assert line.fragments[success_index - 1] == ("class:meta", " ")
    assert result_line.text == "    ↳ Found the issue…"
    assert result_line.show_spinner is False


def test_compact_sub_agent_colors_continue_across_tool_batches() -> None:
    from klaude_code.protocol.models import SubAgentState
    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer()
    states = (
        ("batch-a-1", "batch-a", 1, 2),
        ("batch-a-0", "batch-a", 0, 2),
        ("batch-b-0", "batch-b", 0, 1),
    )

    for session_id, batch_id, batch_index, batch_size in states:
        renderer.register_session(
            session_id,
            SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="inspect status",
                sub_agent_prompt="prompt",
                parent_tool_batch_id=batch_id,
                parent_tool_batch_index=batch_index,
                parent_tool_batch_size=batch_size,
            ),
        )

    assert renderer._sessions["batch-a-0"].color_index == 1
    assert renderer._sessions["batch-a-1"].color_index == 2
    assert renderer._sessions["batch-b-0"].color_index == 3

    renderer.reset_replay_state()
    renderer.register_session(
        "batch-a-replay",
        SubAgentState(
            sub_agent_type="finder",
            sub_agent_desc="inspect status",
            sub_agent_prompt="prompt",
            parent_tool_batch_id="batch-a",
            parent_tool_batch_index=0,
            parent_tool_batch_size=2,
        ),
    )

    assert renderer._sessions["batch-a-replay"].color_index == 1


@pytest.mark.parametrize("start_first", [False, True])
@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
def test_background_snapshot_and_task_start_keep_launch_and_status_colors(
    monkeypatch: pytest.MonkeyPatch, start_first: bool, detail: Detail
) -> None:
    from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference
    from klaude_code.protocol.models import SubAgentState
    from klaude_code.tui.commands import PromptStatusLine
    from klaude_code.tui.machine import DisplayStateMachine
    from klaude_code.tui.renderer import TUICommandRenderer

    async def test() -> None:
        monkeypatch.setattr("klaude_code.tui.renderer.SPINNER_UPDATE_MIN_INTERVAL_S", 0)
        status: list[tuple[PromptStatusLine, ...]] = []
        shared_detail = TranscriptDetail(detail)
        machine = DisplayStateMachine(shared_detail)
        renderer = TUICommandRenderer(detail=shared_detail, status_sink=lambda lines, _: status.append(lines))
        console = _renderer_console(renderer)
        renderer.set_progress_ui_suspended(True)
        launches: list[RenderableType] = []
        monkeypatch.setattr(renderer, "print", lambda row=None: launches.append(row) if row is not None else None)
        await renderer.execute(machine.transition(events.TaskStartEvent(session_id="main")))
        for index in range(2):
            await renderer.execute(
                machine.transition(
                    events.ToolCallEvent(
                        session_id="main",
                        tool_call_id=f"call-{index}",
                        tool_name=tools.AGENT,
                        arguments=json.dumps({"type": "finder", "description": f"inspect-{index}"}),
                        tool_batch_id="batch",
                        tool_batch_index=index,
                        tool_batch_size=2,
                    )
                )
            )
        launch_rows = list(launches)
        snapshots: list[BackgroundTaskSnapshot] = []
        for index in (1, 0):
            state = SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc=f"inspect-{index}",
                sub_agent_prompt="private prompt",
                model="child-model",
                parent_tool_batch_id="batch",
                parent_tool_batch_index=index,
                parent_tool_batch_size=2,
            )
            start = events.TaskStartEvent(session_id=f"child-{index}", parent_session_id="main", sub_agent_state=state)
            snapshot = BackgroundTaskSnapshot(
                ref=TaskReference(
                    kind="agent",
                    owner_session_id="main",
                    task_id=f"task-{index}",
                    run_id=f"run-{index}",
                    session_id=f"child-{index}",
                ),
                status="running",
                description=state.sub_agent_desc,
                agent_type=state.sub_agent_type,
                parent_tool_batch_id=state.parent_tool_batch_id,
                parent_tool_batch_index=state.parent_tool_batch_index,
                parent_tool_batch_size=state.parent_tool_batch_size,
                started_at=start.timestamp,
                delivery_id=f"delivery-{index}",
            )
            if start_first:
                await renderer.execute(machine.transition(start))
            # A queued task without a session must not consume a temporary color slot.
            pending = snapshot.model_copy(deep=True)
            pending.ref.session_id = None
            before = renderer._sub_agent_color_index
            await renderer.execute(
                machine.transition(events.BackgroundTasksUpdatedEvent(session_id="main", tasks=[*snapshots, pending]))
            )
            assert f"task:task-{index}" not in renderer._sessions
            assert f"task:task-{index}" not in machine._sessions
            assert renderer._sub_agent_color_index == before
            snapshots.append(snapshot)
            await renderer.execute(
                machine.transition(events.BackgroundTasksUpdatedEvent(session_id="main", tasks=snapshots))
            )
            color = renderer.themes.sub_agent_styles[index + 1]
            child = renderer._sessions[f"child-{index}"]
            assert child.color == color
            if not start_first and detail is Detail.COMPACT:
                assert any("Initializing" in line.text for line in status[-1])
            identity_style = next(
                style for line in status[-1] for style, text in line.fragments if f"inspect-{index}" in text
            )
            assert color.color is not None
            assert f"fg:{color.color.get_truecolor().hex}" in identity_style
            for event in (start, start, events.AssistantTextStartEvent(session_id=f"child-{index}")):
                await renderer.execute(machine.transition(event))
                assert renderer._sessions[f"child-{index}"].color == color
            # A later sparse snapshot and top-level registration cannot downgrade the child.
            await renderer.execute(
                machine.transition(events.BackgroundTasksUpdatedEvent(session_id="main", tasks=snapshots))
            )
            renderer.register_session(f"child-{index}")
            assert child.sub_agent_state == state
            assert child.color == color
            segment = next(
                segment for row in launch_rows for segment in console.render(row) if f"inspect-{index}" in segment.text
            )
            assert segment.style is not None and segment.style.color == color.color

    asyncio.run(test())


@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
@pytest.mark.parametrize("multiple", [False, True])
def test_agent_launch_reuses_child_identity_color(
    monkeypatch: pytest.MonkeyPatch, detail: Detail, multiple: bool
) -> None:
    from klaude_code.protocol.models import SubAgentState
    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer(detail=TranscriptDetail(detail))
    console = _renderer_console(renderer)
    launches: list[RenderableType] = []
    monkeypatch.setattr(renderer, "print", lambda row: launches.append(row))

    for replay in range(2):
        if replay:
            renderer.reset_replay_state()
        launches.clear()
        for index in range(2):
            renderer.display_tool_call(
                events.ToolCallEvent(
                    session_id="main",
                    tool_call_id=f"call-{index}",
                    tool_name=tools.AGENT,
                    arguments=json.dumps({"type": "finder", "description": f"inspect-{index}"}),
                    tool_batch_id="batch" if multiple else f"batch-{index}",
                    tool_batch_index=index if multiple else 0,
                    tool_batch_size=2 if multiple else 1,
                )
            )
        # Children can start in a different order from their launch rows.
        for index in (1, 0):
            renderer.register_session(
                f"child-{index}",
                SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc=f"inspect-{index}",
                    sub_agent_prompt="prompt",
                    parent_tool_batch_id="batch" if multiple else f"batch-{index}",
                    parent_tool_batch_index=index if multiple else 0,
                    parent_tool_batch_size=2 if multiple else 1,
                ),
            )
        for index, row in enumerate(launches):
            color = renderer._get_session_sub_agent_color(f"child-{index}").color
            assert color == renderer.themes.sub_agent_styles[index + 1].color
            segments = list(console.render(row))
            # The identity color marks the child's own text, as a foreground only.
            for label in ("Finder", f"inspect-{index}"):
                segment = next(segment for segment in segments if label in segment.text)
                assert segment.style is not None
                assert segment.style.color == color
                assert segment.style.bgcolor is None
            if multiple:
                prefix = next(segment for segment in segments if "↳" in segment.text)
                assert prefix.style is not None
                assert prefix.style.color == color
                assert prefix.style.bgcolor is None
            # The `Launch` chrome stays neutral, and nothing paints a sub-agent background.
            if index == 0 or not multiple:
                mark = next(segment for segment in segments if "◈" in segment.text)
                assert mark.style == console.get_style("tool.mark")
                name = next(segment for segment in segments if "Launch" in segment.text)
                assert name.style == console.get_style("tool.name")
                hint = next(segment for segment in segments if "in background" in segment.text)
                assert hint.style == console.get_style("metadata.dim")
            assert all(segment.style is None or segment.style.bgcolor is None for segment in segments)


@pytest.mark.parametrize("boundary", ["same-batch", "different-batch", "other-output"])
def test_multi_agent_launch_heading_respects_batch_and_output_boundaries(boundary: str) -> None:
    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer()
    console = _renderer_console(renderer)
    first = events.ToolCallEvent(
        session_id="main",
        tool_call_id="call-a",
        tool_name=tools.AGENT,
        arguments='{"type": "finder", "description": "inspect-a"}',
        tool_batch_id="batch-a",
        tool_batch_index=0,
        tool_batch_size=2,
    )
    renderer.display_tool_call(first)
    if boundary == "other-output":
        renderer.print(Text("other output"))
    renderer.display_tool_call(
        first.model_copy(
            update={
                "tool_call_id": "call-b",
                "arguments": '{"type": "finder", "description": "inspect-b"}',
                "tool_batch_id": "batch-b" if boundary == "different-batch" else "batch-a",
                "tool_batch_index": 0 if boundary == "different-batch" else 1,
            }
        )
    )
    output = _console_output(console)
    assert output.count("◈ Launch  in background") == (1 if boundary == "same-batch" else 2)
    assert "↳ Finder inspect-a" in output and "↳ Finder inspect-b" in output


def test_hidden_nested_agent_launches_reserve_same_colors_as_full_mode() -> None:
    from klaude_code.protocol.models import SubAgentState
    from klaude_code.tui.renderer import TUICommandRenderer

    colors: dict[Detail, list[int | None]] = {}
    for detail in (Detail.COMPACT, Detail.FULL):
        renderer = TUICommandRenderer(detail=TranscriptDetail(detail))
        _renderer_console(renderer)
        renderer.register_session(
            "parent",
            SubAgentState(sub_agent_type="general-purpose-fork-context", sub_agent_desc="parent", sub_agent_prompt=""),
        )
        for batch_id in ("batch-a", "batch-b"):
            displayed = renderer.display_tool_call(
                events.ToolCallEvent(
                    session_id="parent",
                    tool_call_id=batch_id,
                    tool_name=tools.AGENT,
                    arguments='{"type": "finder", "description": "nested"}',
                    tool_batch_id=batch_id,
                    tool_batch_index=0,
                    tool_batch_size=1,
                )
            )
            assert displayed is (detail is Detail.FULL)
        for batch_id in ("batch-b", "batch-a"):
            renderer.register_session(
                batch_id,
                SubAgentState(
                    sub_agent_type="finder",
                    sub_agent_desc="nested",
                    sub_agent_prompt="",
                    parent_tool_batch_id=batch_id,
                    parent_tool_batch_index=0,
                    parent_tool_batch_size=1,
                ),
            )
        colors[detail] = [renderer._sessions[batch_id].color_index for batch_id in ("batch-a", "batch-b")]
    assert colors[Detail.COMPACT] == colors[Detail.FULL] == [2, 3]


@pytest.mark.parametrize("detail", [Detail.COMPACT, Detail.FULL])
def test_active_sub_agent_status_preserves_identity_text_in_both_modes(detail: Detail) -> None:
    from klaude_code.protocol.models import SubAgentState
    from klaude_code.tui.commands import PromptStatusLine, SpinnerStatusLine
    from klaude_code.tui.components.rich.theme import ThemeKey
    from klaude_code.tui.renderer import TUICommandRenderer

    status_updates: list[tuple[tuple[PromptStatusLine, ...], str | None]] = []
    renderer = TUICommandRenderer(
        detail=TranscriptDetail(detail), status_sink=lambda lines, separator: status_updates.append((lines, separator))
    )
    _renderer_console(renderer)
    renderer.register_session(
        "child",
        SubAgentState(sub_agent_type="finder", sub_agent_desc="inspect status", sub_agent_prompt="prompt"),
    )
    renderer.set_progress_ui_suspended(True)
    renderer.spinner_start()
    tool_status = Text()
    tool_status.append("Bash", style=ThemeKey.TOOL_NAME)
    tool_status.append(" inspect files ✓")
    transcript_tool_segment = next(
        segment for segment in renderer.console.render(tool_status) if "Bash" in segment.text
    )
    assert transcript_tool_segment.style is not None
    assert transcript_tool_segment.style.bold is True
    active_status = Text()
    active_status.append("Finder", style=ThemeKey.STATUS_TEXT_BOLD)
    active_status.append(": ", style=ThemeKey.STATUS_TEXT)
    description_start = len(active_status)
    active_status.append("inspect status", style=ThemeKey.STATUS_TEXT)
    active_status.stylize("italic", description_start, len(active_status))
    active_status.append(" · Thinking… · 2s", style=ThemeKey.STATUS_HINT)
    renderer.spinner_update(
        status_lines=(
            SpinnerStatusLine(text=active_status, session_id="child"),
            SpinnerStatusLine(text=tool_status, session_id="child", sub_agent_continuation=True),
        )
    )

    line, tool_line = status_updates[-1][0]
    compact = detail == Detail.COMPACT
    body = "Finder: inspect status · Thinking… · 2s"
    assert line.text == (f"  ● {body}" if compact else body)
    assert line.show_spinner is False
    assert line.inline_spinner is compact
    assert line.refresh_elapsed is not compact
    assert "".join(text for _, text in line.fragments) == body
    title_style = next(style for style, text in line.fragments if "Finder" in text)
    colon_style = next(style for style, text in line.fragments if ": " in text)
    description_style = next(style for style, text in line.fragments if "inspect status" in text)
    identity_color = renderer._get_session_sub_agent_color("child").color
    assert identity_color is not None
    assert title_style.startswith(f"fg:{identity_color.get_truecolor().hex}")
    assert "bold" in title_style
    assert "bold" not in colon_style
    assert "italic" not in colon_style
    assert "bold" not in description_style
    assert "italic" in description_style
    assert tool_line.text == ("    ↳ Bash inspect files ✓" if compact else "Bash inspect files ✓")
    assert tool_line.show_spinner is False
    assert tool_line.inline_spinner is False
    assert tool_line.refresh_elapsed is False
    tool_name_style = next(style for style, text in tool_line.fragments if "Bash" in text)
    assert "bold" in tool_name_style
    tool_description_style = next(style for style, text in tool_line.fragments if "inspect files" in text)
    assert "bold" not in tool_description_style


def test_interactive_status_snapshot_does_not_use_rich_shimmer(monkeypatch) -> None:
    from klaude_code.tui.commands import SpinnerStatusLine
    from klaude_code.tui.components.rich import status as status_module
    from klaude_code.tui.renderer import TUICommandRenderer

    def _unexpected_shimmer(_text: str) -> list[tuple[str, float]]:
        raise AssertionError("interactive status should use only the prompt-toolkit spinner")

    monkeypatch.setattr(status_module, "_shimmer_profile", _unexpected_shimmer)
    renderer = TUICommandRenderer(status_sink=lambda lines, separator: None)
    _renderer_console(renderer)
    renderer.set_progress_ui_suspended(True)
    renderer.spinner_start()
    renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("Bashing…")),))


def test_display_image_prints_caption_then_image(monkeypatch, tmp_path: Path) -> None:
    from klaude_code.tui import renderer as renderer_module
    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer()
    output = io.StringIO()
    renderer.console = Console(file=output, theme=renderer.themes.app_theme, width=100, force_terminal=False)
    renderer.console.push_theme(renderer.themes.markdown_theme)

    called: list[str] = []

    def _fake_print_kitty_image(file_path: str, *, file: io.StringIO | None = None) -> None:
        called.append(file_path)
        (file or output).write("<image>\n")

    monkeypatch.setattr(renderer_module, "print_kitty_image", _fake_print_kitty_image)

    image_path = tmp_path / "demo.png"
    image_path.write_bytes(b"image")
    renderer.display_image(str(image_path), "Demo")

    assert called == [str(image_path)]
    rendered = output.getvalue()
    assert "\n↓ Demo\n" in rendered
    assert "<image>\n" in rendered
    assert rendered.index("↓ Demo") < rendered.index("<image>\n")


def test_display_image_renders_missing_file_as_indented_tool_output(monkeypatch, tmp_path: Path) -> None:
    from klaude_code.tui.components.rich.theme import ThemeKey
    from klaude_code.tui.components.tools import TOOL_SUBJECT_INDENT, AdaptiveIndent
    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer()
    rendered: list[RenderableType] = []
    monkeypatch.setattr(renderer, "print", rendered.append)

    missing_path = tmp_path / "missing.png"
    renderer.display_image(str(missing_path))

    assert len(rendered) == 1
    padded = rendered[0]
    assert isinstance(padded, AdaptiveIndent)
    assert padded.indent == TOOL_SUBJECT_INDENT
    inner = padded.renderable
    assert isinstance(inner, Text)
    assert inner.plain == f"Image not found: {missing_path}"
    assert inner.style == ThemeKey.TOOL_RESULT

    output = io.StringIO()
    console = Console(file=output, width=12, force_terminal=False, theme=renderer.themes.app_theme)
    console.print(padded)
    assert output.getvalue().strip().startswith("Image")


def test_display_bash_command_delta_shows_hidden_lines_indicator_and_latest_tail_lines() -> None:
    from klaude_code.tui.components.tools import BASH_OUTPUT_LEFT_PADDING
    from klaude_code.tui.renderer import BASH_LIVE_TAIL_MAX_LINES, TUICommandRenderer

    stream_updates, _full_updates, _sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=_sink)
    console = _renderer_console(renderer)

    renderer.display_bash_command_delta(
        events.BashCommandOutputDeltaEvent(
            session_id="s",
            content="".join(f"line-{i}\n" for i in range(12)),
        )
    )

    assert renderer._stream_renderable is not None
    lines = [
        "".join(segment.text for segment in line if not segment.control).rstrip()
        for line in console.render_lines(renderer._stream_renderable, console.options, pad=False)
    ]
    hidden = 12 - BASH_LIVE_TAIL_MAX_LINES
    assert lines[0] == f"{' ' * BASH_OUTPUT_LEFT_PADDING}… (more {hidden} lines)"
    assert lines[1:] == [f"{' ' * BASH_OUTPUT_LEFT_PADDING}line-{i}" for i in range(hidden, 12)]
    assert stream_updates[-1] == tuple(lines)


def test_display_bash_command_delta_ellipsizes_long_lines_without_wrapping() -> None:
    from klaude_code.tui.components.tools import BASH_OUTPUT_LEFT_PADDING
    from klaude_code.tui.renderer import TUICommandRenderer

    stream_updates, _full_updates, sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=sink)
    renderer.console = Console(file=io.StringIO(), theme=renderer.themes.app_theme, width=40, force_terminal=False)

    renderer.display_bash_command_delta(events.BashCommandOutputDeltaEvent(session_id="s", content=f"{'x' * 50}\n"))

    assert stream_updates[-1] == (f"{' ' * BASH_OUTPUT_LEFT_PADDING}{'x' * 27}…",)


def test_bash_live_tail_throttles_renders_and_flushes_trailing_content() -> None:
    import asyncio

    from klaude_code.tui.renderer import BASH_LIVE_TAIL_MIN_INTERVAL_S, TUICommandRenderer

    stream_updates, _full_updates, _sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=_sink)
    _renderer_console(renderer)

    async def _scenario() -> None:
        renderer.display_bash_command_start(events.BashCommandStartEvent(session_id="s", command="spam"))
        renderer.display_bash_command_delta(events.BashCommandOutputDeltaEvent(session_id="s", content="one\n"))
        renders_after_first = len(stream_updates)
        assert any("one" in line for line in stream_updates[-1])

        # A burst within the throttle window must not repaint immediately...
        renderer.display_bash_command_delta(events.BashCommandOutputDeltaEvent(session_id="s", content="two\n"))
        renderer.display_bash_command_delta(events.BashCommandOutputDeltaEvent(session_id="s", content="three\n"))
        assert len(stream_updates) == renders_after_first

        # ...but the trailing flush must render the accumulated tail.
        await asyncio.sleep(BASH_LIVE_TAIL_MIN_INTERVAL_S + 0.03)
        assert len(stream_updates) > renders_after_first
        assert any("three" in line for line in stream_updates[-1])

    asyncio.run(_scenario())


def test_compact_thinking_preview_keeps_tail_out_of_scrollback() -> None:
    import asyncio

    from klaude_code.tui.commands import AppendThinking, EndThinkingStream, StartThinkingStream
    from klaude_code.tui.input.pt_theme import CLASS_THINKING
    from klaude_code.tui.renderer import THINKING_LIVE_TAIL_MAX_LINES, TUICommandRenderer

    updates: list[tuple[tuple[str, ...], bool, str]] = []
    renderer = TUICommandRenderer(stream_sink=lambda *args: updates.append(args))
    console = _renderer_console(renderer)

    # Blank lines between paragraphs must not eat rows of a 3-row window.
    reasoning = "\n\n".join(f"paragraph {index}" for index in range(6))
    asyncio.run(
        renderer.execute(
            [
                StartThinkingStream(session_id="main"),
                AppendThinking(session_id="main", content=reasoning),
            ]
        )
    )

    lines, end_of_stream, style_class = updates[-1]
    assert [line.strip() for line in lines] == [f"paragraph {index}" for index in range(3, 6)]
    assert len(lines) == THINKING_LIVE_TAIL_MAX_LINES
    assert end_of_stream is False
    assert style_class == CLASS_THINKING
    assert _console_output(console) == ""

    asyncio.run(renderer.execute([EndThinkingStream(session_id="main")]))

    assert updates[-1][0] == ()
    assert updates[-1][1] is True
    assert renderer._thinking_live_buffer == ""
    assert _console_output(console) == ""

    renderer.print("next tool line")

    assert updates[-1][0] == ()
    assert updates[-1][1] is True


def test_compact_thinking_preview_throttles_renders_and_flushes_trailing_content() -> None:
    import asyncio

    from klaude_code.tui.commands import AppendThinking, StartThinkingStream
    from klaude_code.tui.renderer import THINKING_LIVE_TAIL_MIN_INTERVAL_S, TUICommandRenderer

    updates: list[tuple[str, ...]] = []
    renderer = TUICommandRenderer(stream_sink=lambda lines, *_rest: updates.append(lines))
    _renderer_console(renderer)

    async def _scenario() -> None:
        await renderer.execute(
            [
                StartThinkingStream(session_id="main"),
                AppendThinking(session_id="main", content="first thought\n"),
            ]
        )
        renders_after_first = len(updates)
        assert any("first thought" in line for line in updates[-1])

        await renderer.execute(
            [
                AppendThinking(session_id="main", content="second thought\n"),
                AppendThinking(session_id="main", content="third thought\n"),
            ]
        )
        assert len(updates) == renders_after_first

        await asyncio.sleep(THINKING_LIVE_TAIL_MIN_INTERVAL_S + 0.03)
        assert len(updates) > renders_after_first
        assert any("third thought" in line for line in updates[-1])

    asyncio.run(_scenario())


def test_stop_cancels_pending_compact_thinking_preview_render() -> None:
    import asyncio

    from klaude_code.tui.commands import AppendThinking, StartThinkingStream
    from klaude_code.tui.renderer import THINKING_LIVE_TAIL_MIN_INTERVAL_S, TUICommandRenderer

    updates: list[tuple[str, ...]] = []
    renderer = TUICommandRenderer(stream_sink=lambda lines, *_rest: updates.append(lines))
    _renderer_console(renderer)

    async def _scenario() -> None:
        await renderer.execute(
            [
                StartThinkingStream(session_id="main"),
                AppendThinking(session_id="main", content="first thought\n"),
                AppendThinking(session_id="main", content="second thought\n"),
            ]
        )
        assert renderer._thinking_live_flush_handle is not None

        await renderer.stop()

        assert updates[-1] == ()
        assert renderer._thinking_live_flush_handle is None
        updates_after_stop = len(updates)
        await asyncio.sleep(THINKING_LIVE_TAIL_MIN_INTERVAL_S + 0.03)
        assert len(updates) == updates_after_stop

    asyncio.run(_scenario())


def test_spinner_update_dedupes_identical_dynamic_content() -> None:
    from klaude_code.tui.commands import SpinnerStatusLine
    from klaude_code.tui.components.rich.status import DynamicText, ResponsiveDynamicText
    from klaude_code.tui.renderer import TUICommandRenderer

    status_updates: list[tuple[tuple[object, ...], str | None]] = []
    renderer = TUICommandRenderer(status_sink=lambda lines, separator: status_updates.append((lines, separator)))
    _renderer_console(renderer)
    renderer.set_progress_ui_suspended(True)
    renderer.spinner_start()

    emits_after_start = len(status_updates)

    def _update(content: str, *, right: str) -> None:
        renderer.spinner_update(
            metadata_text=ResponsiveDynamicText(lambda: Text(right), lambda: Text(right)),
            status_lines=(SpinnerStatusLine(text=DynamicText(lambda: Text(content))),),
        )

    _update("Thinking", right="in 1k")
    assert len(status_updates) == emits_after_start + 1

    # New DynamicText / ResponsiveDynamicText instances with identical rendered
    # content must be deduped: nothing visible changed.
    _update("Thinking", right="in 1k")
    _update("Thinking", right="in 1k")
    assert len(status_updates) == emits_after_start + 1

    _update("Composing", right="in 1k")
    assert len(status_updates) == emits_after_start + 2
    _update("Composing", right="in 2k")
    assert len(status_updates) == emits_after_start + 3


def test_spinner_update_throttles_burst_and_flushes_trailing() -> None:
    import asyncio

    from klaude_code.tui.commands import PromptStatusLine, SpinnerStatusLine
    from klaude_code.tui.renderer import SPINNER_UPDATE_MIN_INTERVAL_S, TUICommandRenderer

    status_updates: list[tuple[tuple[PromptStatusLine, ...], str | None]] = []
    renderer = TUICommandRenderer(status_sink=lambda lines, separator: status_updates.append((lines, separator)))
    _renderer_console(renderer)
    renderer.set_progress_ui_suspended(True)

    async def _scenario() -> None:
        renderer.spinner_start()
        emits_after_start = len(status_updates)

        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("one")),))
        assert len(status_updates) == emits_after_start + 1

        # Distinct updates inside the throttle window coalesce: no immediate emit.
        renderer.spinner_update(
            status_lines=(SpinnerStatusLine(text=Text("two")),),
        )
        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("three")),))
        assert len(status_updates) == emits_after_start + 1

        # The trailing flush applies the newest state exactly once.
        await asyncio.sleep(SPINNER_UPDATE_MIN_INTERVAL_S + 0.05)
        assert len(status_updates) == emits_after_start + 2
        assert status_updates[-1][0][0].text == "three"

        # spinner_stop flushes any pending state synchronously.
        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("four")),))
        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("five")),))
        renderer.spinner_stop()
        assert any(update[0] and update[0][0].text == "five" for update in status_updates)

    asyncio.run(_scenario())


def test_manual_status_flush_cancels_scheduled_flush() -> None:
    import asyncio

    from klaude_code.tui.commands import PromptStatusLine, SpinnerStatusLine
    from klaude_code.tui.renderer import SPINNER_UPDATE_MIN_INTERVAL_S, TUICommandRenderer

    status_updates: list[tuple[tuple[PromptStatusLine, ...], str | None]] = []
    renderer = TUICommandRenderer(status_sink=lambda lines, separator: status_updates.append((lines, separator)))
    _renderer_console(renderer)
    renderer.set_progress_ui_suspended(True)

    async def _scenario() -> None:
        renderer.spinner_start()
        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("one")),))
        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("two")),))
        assert renderer._spinner_flush_handle is not None

        # A periodic refresh applies the pending update immediately and must
        # cancel the scheduled flush so the next update starts a fresh window.
        await asyncio.sleep(0.01)
        emits_before_refresh = len(status_updates)
        renderer.refresh_prompt_status()
        assert len(status_updates) == emits_before_refresh + 1
        assert renderer._spinner_flush_handle is None

        renderer.spinner_update(status_lines=(SpinnerStatusLine(text=Text("three")),))
        assert renderer._spinner_flush_handle is not None
        await asyncio.sleep(SPINNER_UPDATE_MIN_INTERVAL_S + 0.05)
        assert status_updates[-1][0][0].text == "three"

    asyncio.run(_scenario())


def test_display_bash_command_end_clears_live_tail() -> None:
    from klaude_code.tui.renderer import TUICommandRenderer

    stream_updates, _full_updates, _sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=_sink)
    _renderer_console(renderer)

    renderer.display_bash_command_delta(events.BashCommandOutputDeltaEvent(session_id="s", content="hello"))
    assert renderer._stream_renderable is not None

    renderer.display_bash_command_end(events.BashCommandEndEvent(session_id="s"))

    assert renderer._stream_renderable is None
    assert renderer._bash_stream_active is False
    assert stream_updates[-1] == ()
    renderer.print("  $ Bash    done ✓")
    assert stream_updates[-1] == ()


def test_bash_mode_delta_uses_live_tail_renderable() -> None:
    from klaude_code.tui.components.tools import BASH_OUTPUT_LEFT_PADDING
    from klaude_code.tui.renderer import TUICommandRenderer

    stream_updates, _full_updates, _sink = _make_stream_recorder()
    renderer = TUICommandRenderer(stream_sink=_sink)
    console = _renderer_console(renderer)

    renderer.display_bash_command_start(events.BashCommandStartEvent(session_id="s", command="echo hi"))
    renderer.display_bash_command_delta(events.BashCommandOutputDeltaEvent(session_id="s", content="hello\n"))

    assert renderer._stream_renderable is not None
    lines = [
        "".join(segment.text for segment in line if not segment.control).rstrip()
        for line in console.render_lines(renderer._stream_renderable, console.options, pad=False)
    ]
    assert lines == [f"{' ' * BASH_OUTPUT_LEFT_PADDING}hello"]
    assert stream_updates[-1] == tuple(lines)
