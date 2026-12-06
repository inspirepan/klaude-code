import asyncio
import io

import pytest
from rich.console import Console

from klaude_code.protocol import events
from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference
from klaude_code.protocol.models import TaskMetadata, TaskMetadataItem, Usage
from klaude_code.tui.commands import BackgroundTasksStatus, RenderTaskMetadata
from klaude_code.tui.components.metadata import render_task_metadata
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.transcript_detail import Detail


def _render_metadata(event: events.TaskMetadataEvent, *, width: int, compact: bool) -> str:
    console = Console(width=width, record=True, force_terminal=False, theme=get_theme().app_theme)
    renderable = render_task_metadata(event, detail=Detail.COMPACT if compact else Detail.FULL)
    assert renderable is not None
    console.print(renderable)
    return console.export_text(styles=False)


@pytest.mark.parametrize(
    ("input_tokens", "recorded_rate", "expected_input", "expected_rate"),
    [(200, 0.9, 200, "75%"), (200, None, 200, "75%"), (1200, None, 200, None), (1200, 0.9, 200, "90%")],
)
def test_metadata_uses_legacy_bedrock_input_when_cache_exceeds_recorded_input(
    input_tokens: int, recorded_rate: float | None, expected_input: int, expected_rate: str | None
) -> None:
    metadata = TaskMetadata(
        model_name="claude",
        provider="aws-bedrock",
        usage=Usage(input_tokens=input_tokens, cached_tokens=900, cache_write_tokens=100, cache_hit_rate=recorded_rate),
    )
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    full = _render_metadata(event, width=120, compact=False)
    assert f"in {expected_input}" in full
    assert "cache 900" in full
    if expected_rate is None:
        assert "%" not in full
    else:
        assert f"({expected_rate})" in full
    assert f"↑{expected_input}" in _render_metadata(event, width=120, compact=True)


def test_task_metadata_wraps_details_under_identity_column() -> None:
    usage = Usage(
        input_tokens=10300,
        output_tokens=905,
        reasoning_tokens=382,
        context_size=11200,
        context_limit=400000,
        max_tokens=128000,
        throughput_tps=49.9,
        input_cost=0.01,
        output_cost=0.0207,
    )
    metadata = TaskMetadata(
        model_name="gpt-5.3-codex",
        provider="openai/codex",
        usage=usage,
        step_count=1,
        task_duration_s=18,
    )
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    console = Console(width=80, record=True, force_terminal=False)
    console.print(render_task_metadata(event))

    lines = [line.rstrip() for line in console.export_text(styles=False).splitlines()]
    assert len(lines) >= 2
    flattened = " ".join(line.strip() for line in lines)
    assert "18s" in flattened
    assert "49.9 tok/s" in flattened
    assert "1 step" in flattened
    assert not lines[1].startswith("•")

    indent = len(lines[1]) - len(lines[1].lstrip(" "))
    assert indent >= 2


def test_sub_agent_description_shows_before_token_details() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main-model"),
            sub_agent_task_metadata=[
                TaskMetadata(
                    sub_agent_name="research",
                    description="scan repo",
                    model_name="sub-model",
                    usage=Usage(input_tokens=1000, output_tokens=200),
                )
            ],
        ),
    )

    console = Console(width=120, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(event))
    output = console.export_text(styles=False)

    model_idx = output.find("sub-model")
    description_idx = output.find("scan repo")
    token_idx = output.find("in 1k")

    assert model_idx != -1
    assert description_idx != -1
    assert token_idx != -1
    assert description_idx < model_idx < token_idx


def test_sub_agent_identity_splits_name_and_model_on_narrow_width() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main-model"),
            sub_agent_task_metadata=[
                TaskMetadata(
                    sub_agent_name="finder",
                    description="tool flow scan",
                    model_name="anthropic/claude-haiku-4.5",
                    provider="google/gemini",
                    usage=Usage(input_tokens=1200, output_tokens=300),
                )
            ],
        ),
    )

    console = Console(width=78, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(event))
    lines = [line.rstrip() for line in console.export_text(styles=False).splitlines()]

    finder_idx = next(i for i, line in enumerate(lines) if "finder" in line)
    model_idx = next(i for i, line in enumerate(lines) if "anthropic/claude-haiku-4.5" in line)

    assert model_idx == finder_idx + 1


def test_task_metadata_shows_cache_write_tokens() -> None:
    usage = Usage(
        input_tokens=30_000,
        cached_tokens=20_000,
        cache_write_tokens=5_000,
        output_tokens=2_000,
    )
    metadata = TaskMetadata(model_name="claude-sonnet-4-6", usage=usage)
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    console = Console(width=120, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(event))
    output = console.export_text(styles=False)

    assert "in 5k" in output
    assert "cache 20k" in output
    assert "cache write 5k" in output


def test_task_metadata_hides_empty_zero_cost() -> None:
    metadata = TaskMetadata(
        model_name="claude-sonnet-4-6",
        usage=Usage(input_cost=0.0, output_cost=0.0, cache_read_cost=0.0),
    )
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    console = Console(width=120, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(event))
    output = console.export_text(styles=False)

    assert "cost" not in output


def _make_sub_agent(description: str, *, input_tokens: int, reasoning_tokens: int = 0) -> TaskMetadata:
    return TaskMetadata(
        sub_agent_name="general-purpose",
        description=description,
        model_name="sub-model",
        provider="prov",
        usage=Usage(
            input_tokens=input_tokens,
            output_tokens=2_000 + reasoning_tokens,
            reasoning_tokens=reasoning_tokens,
            input_cost=0.5,
            throughput_tps=50.0,
        ),
        task_duration_s=180,
        step_count=5,
    )


def _multi_sub_agent_event() -> events.TaskMetadataEvent:
    return events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main-model"),
            sub_agent_task_metadata=[
                _make_sub_agent("first task", input_tokens=80_900, reasoning_tokens=3_500),
                _make_sub_agent("second longer task", input_tokens=1_143_400),
            ],
        ),
    )


def test_multiple_sub_agents_align_metric_columns_on_wide_console() -> None:
    console = Console(width=200, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(_multi_sub_agent_event()))
    lines = console.export_text(styles=False).splitlines()

    metric_lines = [line for line in lines if "cost $" in line and "total cost" not in line]
    assert len(metric_lines) == 2
    for line in metric_lines:
        assert " · " not in line

    for marker in ("in ", "out ", "cost $", "tok/s", "steps"):
        positions = {line.find(marker) for line in metric_lines}
        assert len(positions) == 1, f"column {marker!r} not aligned: {metric_lines}"

    identity_lines = [line for line in lines if "sub-model via prov" in line]
    assert len(identity_lines) == 2
    assert len({line.find("sub-model via prov") for line in identity_lines}) == 1


def test_multiple_sub_agents_fall_back_to_flow_style_on_narrow_console() -> None:
    console = Console(width=60, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(_multi_sub_agent_event()))
    output = console.export_text(styles=False)

    assert "in 80.9k out 2k thought 3.5k" in output
    assert " · " not in output


@pytest.mark.parametrize("width", [60, 200])
def test_child_cost_tree_starts_guides_at_col_two_and_content_at_col_six(width: int) -> None:
    lines = _render_metadata(_multi_sub_agent_event(), width=width, compact=False).splitlines()
    identity_rows = [line for line in lines if "general-purpose" in line]
    assert len(identity_rows) == 2
    assert all(line.index("├") == 2 and line.index("general-purpose") == 6 for line in identity_rows)
    metric_rows = [line for line in lines if line.lstrip(" │").startswith("in ")]
    assert len(metric_rows) == 2
    assert all(line.index("│") == 2 and line.index("in ") == 6 for line in metric_rows)
    if width == 60:
        model_rows = [line for line in lines if "sub-model" in line]
        assert len(model_rows) == 2
        assert all(line.index("│") == 2 and line.index("sub-model") == 6 for line in model_rows)


def test_single_sub_agent_keeps_flow_style() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main-model"),
            sub_agent_task_metadata=[_make_sub_agent("only task", input_tokens=10_000)],
        ),
    )

    console = Console(width=200, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(event))
    output = console.export_text(styles=False)

    assert "in 10k out 2k" in output


def test_task_metadata_keeps_duration_and_steps_inline_without_worked_summary() -> None:
    metadata = TaskMetadata(model_name="claude-sonnet-4-6", step_count=2, task_duration_s=288)
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    console = Console(width=120, record=True, force_terminal=False, theme=get_theme().app_theme)
    console.print(render_task_metadata(event))
    output = console.export_text(styles=False)

    assert "Worked for" not in output
    assert "4m48s" in output
    assert "2 steps" in output


def test_compact_task_metadata_uses_status_bar_token_symbols() -> None:
    metadata = TaskMetadata(
        model_name="gpt-6.2-sol",
        provider="chatgpt",
        model_label="GPT 6.2 Sol",
        provider_label="ChatGPT",
        usage=Usage(
            input_tokens=30_000,
            cached_tokens=20_000,
            cache_write_tokens=5_000,
            output_tokens=2_382,
            reasoning_tokens=382,
            input_cost=0.01,
            output_cost=0.0107,
        ),
        task_duration_s=18,
    )
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    assert _render_metadata(event, width=120, compact=True) == (
        "• GPT 6.2 Sol via ChatGPT ↑5k ◎20k ⊕5k ↓2k ∵382 $0.0207\n"
    )
    assert _render_metadata(event, width=120, compact=False).splitlines()[0].rstrip() == "• GPT 6.2 Sol via ChatGPT"


@pytest.mark.parametrize(
    ("provider", "provider_label", "model_label", "identity"),
    [
        ("openrouter/Amazon Bedrock", "OpenRouter", "GPT 6.2 Sol", "GPT 6.2 Sol via OpenRouter / Amazon Bedrock"),
        ("openai/codex", "ChatGPT", "GPT 6.2 Sol", "GPT 6.2 Sol via ChatGPT"),
        ("openrouter/Amazon Bedrock", None, None, "gpt-6.2-sol via Amazon Bedrock"),
    ],
)
def test_task_metadata_only_appends_openrouter_upstream_to_provider_labels(
    provider: str, provider_label: str | None, model_label: str | None, identity: str
) -> None:
    metadata = TaskMetadata(
        model_name="gpt-6.2-sol",
        provider=provider,
        model_label=model_label,
        provider_label=provider_label,
        usage=Usage(input_tokens=1_000, output_tokens=200),
    )
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem(main_agent=metadata))

    assert _render_metadata(event, width=120, compact=True) == f"• {identity} ↑1k ↓200\n"
    assert _render_metadata(event, width=120, compact=False).splitlines()[0].rstrip() == f"• {identity}"


def test_compact_task_metadata_shows_sub_agents_and_currency_totals() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(
                model_name="main-model",
                provider="provider/main",
                usage=Usage(input_tokens=1_000, output_tokens=200, input_cost=0.02, currency="CNY"),
                task_duration_s=20,
            ),
            sub_agent_task_metadata=[
                TaskMetadata(
                    sub_agent_name="finder",
                    description="scan repo",
                    model_name="sub-model",
                    model_label="Sub Model",
                    provider="provider/sub",
                    usage=Usage(input_tokens=2_000, output_tokens=300, input_cost=0.01),
                    task_duration_s=5,
                ),
                TaskMetadata(
                    sub_agent_name="general-purpose",
                    description="apply fix",
                    model_name="other-model",
                    provider="provider/other",
                    provider_label="Other Provider",
                    usage=Usage(input_tokens=3_000, output_tokens=400, input_cost=0.03, currency="CNY"),
                    task_duration_s=8,
                ),
            ],
        ),
    )

    assert _render_metadata(event, width=160, compact=True).splitlines() == [
        "• main-model via main ↑1k ↓200 ¥0.0200",
        "  ├─  Finder: scan repo Sub Model via sub ↑2k ↓300 $0.0100 5s",
        "  ├─  GeneralPurpose: apply fix other-model via Other Provider ↑3k ↓400 ¥0.0300 8s",
        "  ╰─  total cost ¥0.0500 $0.0100",
    ]
    expanded = _render_metadata(event, width=160, compact=False)
    assert "• main-model via main" in expanded
    assert "Sub Model via sub" in expanded
    assert "other-model via Other Provider" in expanded
    assert "total cost ¥0.0500 $0.0100" in expanded


def test_compact_task_metadata_preserves_tokens_duration_and_interrupt_on_narrow_console() -> None:
    metadata = TaskMetadata(
        model_name="model",
        provider="provider",
        model_label="Very Long Model Name",
        provider_label="Very Long Provider Name",
        usage=Usage(
            input_tokens=300_000,
            cached_tokens=200_000,
            cache_write_tokens=50_000,
            output_tokens=120_000,
            reasoning_tokens=20_000,
            input_cost=0.1,
        ),
        task_duration_s=18,
    )
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(main_agent=metadata),
        is_partial=True,
    )

    assert _render_metadata(event, width=35, compact=True).strip() == "• ↑50k ◎200k ↓100k ∵20k interrupted"


def test_compact_sub_agent_truncates_identity_before_input_and_output_tokens() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main"),
            sub_agent_task_metadata=[
                TaskMetadata(
                    sub_agent_name="general-purpose",
                    description="inspect\nall metadata paths",
                    model_name="very-long-sub-agent-model",
                    provider="provider/long-provider",
                    usage=Usage(input_tokens=50_000, output_tokens=100_000),
                )
            ],
        ),
    )

    sub_agent_line = _render_metadata(event, width=25, compact=True).splitlines()[1]
    assert sub_agent_line == "  ╰─  General… ↑50k ↓100k"


def test_expanded_task_metadata_marks_interrupt_and_uses_compact_tree_guides() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main-model"),
            sub_agent_task_metadata=[
                TaskMetadata(
                    sub_agent_name="finder",
                    model_name="sub-model",
                    provider="sub-provider",
                    model_label="Sub Model",
                    provider_label="Sub Provider",
                    usage=Usage(input_cost=0.01),
                )
            ],
        ),
        is_partial=True,
    )

    lines = _render_metadata(event, width=120, compact=False).splitlines()
    assert "• main-model interrupted" in lines[0]
    assert any(line.startswith("  ├─  ") and "finder  Sub Model via Sub Provider" in line for line in lines)
    assert lines[-1] == "  ╰─  total cost $0.0100"


def test_task_metadata_hides_zero_total_cost_in_both_modes() -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(model_name="main-model"),
            sub_agent_task_metadata=[TaskMetadata(sub_agent_name="finder", model_name="sub-model")],
        ),
    )

    for compact in (False, True):
        output = _render_metadata(event, width=120, compact=compact)
        assert "total cost" not in output
        assert "  ╰─ " in output


@pytest.mark.parametrize("width", [60, 160])
@pytest.mark.parametrize("interrupted", [False, True])
def test_expanded_background_metadata_has_no_empty_parent_or_redundant_total(width: int, interrupted: bool) -> None:
    event = events.TaskMetadataEvent(
        session_id="test",
        metadata=TaskMetadataItem(
            background_task_id="background-id",
            sub_agent_task_metadata=[_make_sub_agent("scan repo", input_tokens=10_000)],
            is_partial=interrupted,
        ),
    )

    output = _render_metadata(event, width=width, compact=False)
    lines = output.splitlines()
    assert lines[0].startswith("• general-purpose  scan repo")
    assert "in 10k out 2k" in output
    assert "cost $0.5000" in output
    assert "3m00s" in output and "5 steps" in output
    assert ("interrupted" in output) == interrupted
    assert "total cost" not in output
    assert not any(mark in output for mark in ("├─", "╰─"))
    assert all(not line.startswith("in ") for line in lines)


@pytest.mark.parametrize("width", [60, 160])
def test_expanded_background_cost_uses_its_task_description_from_the_snapshot(width: int) -> None:
    output = io.StringIO()
    renderer = TUICommandRenderer()
    renderer.set_transcript_detail(Detail.FULL)
    renderer.console = Console(file=output, width=width, theme=renderer.themes.app_theme)
    task = BackgroundTaskSnapshot(
        ref=TaskReference(kind="agent", owner_session_id="main", task_id="task-a", run_id="run-a"),
        status="completed",
        description="Inspect parser",
        started_at=1,
        delivery_id="task-result:task-a",
    )
    metadata = events.TaskMetadataEvent(
        session_id="main",
        metadata=TaskMetadataItem(
            background_task_id="task-a",
            sub_agent_task_metadata=[
                TaskMetadata(sub_agent_name="finder", model_name="sub-model", usage=Usage(input_cost=0.025))
            ],
        ),
    )
    asyncio.run(
        renderer.execute(
            [
                BackgroundTasksStatus(events.BackgroundTasksUpdatedEvent(session_id="main", tasks=[task])),
                RenderTaskMetadata(metadata),
            ]
        )
    )
    assert "• finder  Inspect parser" in output.getvalue()
    assert "cost $0.0250" in output.getvalue()


def test_compact_task_metadata_hides_empty_block() -> None:
    event = events.TaskMetadataEvent(session_id="test", metadata=TaskMetadataItem())

    assert render_task_metadata(event, detail=Detail.COMPACT) is None
