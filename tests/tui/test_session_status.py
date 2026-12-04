import asyncio
from io import StringIO

import pytest
from rich.console import Console

from klaude_code.protocol import events, tools
from klaude_code.protocol.models import SessionStatsUIExtra, TaskMetadata, Usage
from klaude_code.protocol.models.cache_warming import CacheWarmingStatus
from klaude_code.protocol.models.session_status import SessionStatus
from klaude_code.tui.commands import PromptStatusLine
from klaude_code.tui.components.command_output import render_session_stats
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.display import TUIDisplay

from .test_transcript_rebuild import _welcome
from .test_transcript_toggle import make_envelope, patch_scrollback_writes


@pytest.mark.parametrize(
    ("status", "rendered"),
    [
        (
            CacheWarmingStatus(mode="always", state="scheduled", next_warm_in_s=270, expected_savings=0.075),
            "always · scheduled · in 4m 30s · est. savings $0.075",
        ),
        (
            CacheWarmingStatus(mode="streaming", state="inactive", reason="expected savings below threshold"),
            "streaming · inactive (expected savings below threshold)",
        ),
    ],
)
def test_status_shows_cache_warming_and_includes_its_cost(status: CacheWarmingStatus, rendered: str) -> None:
    stats = SessionStatsUIExtra(
        session_id="session",
        events_file_path="events.jsonl",
        user_messages_count=1,
        assistant_messages_count=1,
        tool_calls_count=0,
        tool_results_count=0,
        total_messages_count=2,
        usage=Usage(input_cost=0.4, cache_read_cost=0.03),
        task_count=1,
        main_agent_by_model=[TaskMetadata(model_name="model", usage=Usage(input_cost=0.4))],
        cache_warm_usage=[Usage(cache_read_cost=0.03)],
        cache_warming=status,
    )
    output = StringIO()
    Console(file=output, width=120, theme=get_theme().app_theme).print(
        render_session_stats(events.SessionStatsEvent(session_id="session", stats=stats))
    )
    assert f"Cache warming  {rendered}" in output.getvalue()
    assert "Total cost  USD 0.4300" in output.getvalue()
    assert "Main agent · USD 0.4000" in output.getvalue()


def test_live_status_survives_history_and_transcript_rebuilds(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        patch_scrollback_writes(monkeypatch)
        updates: list[tuple[PromptStatusLine, ...]] = []
        display = TUIDisplay(on_status_update=lambda lines, *_: updates.append(lines))
        display.set_progress_ui_suspended(True)
        current = SessionStatus.model_validate(
            {
                "category": "needs_you",
                "execution": "running",
                "owned": {"active_agents": 3, "active_shells": 2},
                "attention": [{"kind": "needs_input", "code": "tool", "source_session_id": "child"}],
            }
        )

        async def emit(event: events.Event) -> None:
            await display.consume_envelope(make_envelope(event))

        try:
            await emit(_welcome("old"))
            # session_info arrives before the new session's welcome and history.
            await emit(events.SessionStatusEvent(session_id="main", status=current))
            await emit(_welcome("main"))
            await emit(
                events.ReplayHistoryEvent(
                    session_id="main",
                    updated_at=0,
                    events=[events.InterruptEvent(session_id="main")],
                )
            )
            for control in (events.RefreshDisplayEvent, events.ToggleTranscriptDetailEvent):
                await emit(control(session_id="main"))
                footer = updates[-1][-1]
                assert footer.text == " ◈  Needs input · 3 agents running · 2 background shells running  /tasks"
                assert not footer.show_spinner
            assert not any(isinstance(item, events.SessionStatusEvent) for item in display._tape.snapshot())
            await emit(events.SessionStatusEvent(session_id="main", status=SessionStatus()))
            await emit(events.RefreshDisplayEvent(session_id="main"))
            assert not updates[-1]
        finally:
            await display.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("execution", ["running", "queued"])
def test_status_update_preserves_standalone_compaction(monkeypatch: pytest.MonkeyPatch, execution: str) -> None:
    async def scenario() -> None:
        patch_scrollback_writes(monkeypatch)
        updates: list[tuple[PromptStatusLine, ...]] = []
        display = TUIDisplay(on_status_update=lambda lines, *_: updates.append(lines))
        display.set_progress_ui_suspended(True)

        async def emit(event: events.Event) -> None:
            await display.consume_envelope(make_envelope(event))
            display.refresh_prompt_status()

        try:
            await emit(_welcome("main"))
            await emit(events.CompactionStartEvent(session_id="main", reason="manual"))
            before = updates[-1]
            assert len(before) == 1 and "ompact" in before[0].text
            await emit(
                events.SessionStatusEvent(
                    session_id="main",
                    status=SessionStatus.model_validate({"category": "working", "execution": execution}),
                )
            )
            assert updates[-1] == before
            await emit(events.RefreshDisplayEvent(session_id="main"))
            assert updates[-1] == before
            await emit(events.CompactionEndEvent(session_id="main", reason="manual"))
            if execution == "queued":
                assert [line.text for line in updates[-1]] == ["Queued"]
            else:
                assert not updates[-1]
        finally:
            await display.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("execution", "label"),
    [("queued", "Queued"), ("waiting_agents", "Waiting for agents")],
)
def test_execution_fallback_yields_to_main_activity_and_clears_on_idle(
    monkeypatch: pytest.MonkeyPatch, execution: str, label: str
) -> None:
    async def scenario() -> None:
        patch_scrollback_writes(monkeypatch)
        updates: list[tuple[PromptStatusLine, ...]] = []
        display = TUIDisplay(on_status_update=lambda lines, *_: updates.append(lines))
        display.set_progress_ui_suspended(True)
        status = SessionStatus.model_validate({"category": "working", "execution": execution})

        async def emit(event: events.Event) -> None:
            await display.consume_envelope(make_envelope(event))
            display.refresh_prompt_status()

        try:
            await emit(_welcome("main"))
            await emit(events.SessionStatusEvent(session_id="main", status=status))
            for control in (None, events.RefreshDisplayEvent, events.ToggleTranscriptDetailEvent):
                if control is not None:
                    await emit(control(session_id="main"))
                assert [line.text for line in updates[-1]] == [label]

            await emit(events.TaskStartEvent(session_id="main"))
            await emit(events.ToolCallStartEvent(session_id="main", tool_call_id="read", tool_name=tools.READ))
            await emit(events.SessionStatusEvent(session_id="main", status=status))
            assert len(updates[-1]) == 1
            assert updates[-1][0].text.startswith("Reading")

            await emit(events.TaskFinishEvent(session_id="main", task_result="done"))
            assert [line.text for line in updates[-1]] == [label]
            await emit(events.SessionStatusEvent(session_id="main", status=SessionStatus()))
            assert not updates[-1]
        finally:
            await display.stop()

    asyncio.run(scenario())
