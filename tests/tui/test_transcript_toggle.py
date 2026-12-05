from __future__ import annotations

import asyncio
import io
import re
from types import SimpleNamespace
from typing import Any, cast

import pytest
from prompt_toolkit.key_binding.key_processor import KeyPressEvent
from prompt_toolkit.keys import Keys
from rich.console import Console

from klaude_code.protocol import events
from klaude_code.protocol.models import SubAgentState, TaskMetadata, TaskMetadataItem, Usage
from klaude_code.protocol.models.tool_ui import MarkdownDocUIExtra
from klaude_code.tui import display as display_module
from klaude_code.tui.display import TUIDisplay
from klaude_code.tui.input.key_bindings import create_key_bindings
from klaude_code.tui.renderer import TUICommandRenderer
from klaude_code.tui.transcript_detail import Detail


def make_envelope(event: events.Event) -> events.EventEnvelope:
    event_type = events.event_type_name(event)
    return events.EventEnvelope(
        event_id="test-event",
        event_seq=1,
        session_id=event.session_id,
        operation_id=None,
        task_id=None,
        causation_id=None,
        event_type=event_type,
        durability=events.event_durability(event_type),
        timestamp=event.timestamp,
        event=event,
    )


def patch_scrollback_writes(monkeypatch: Any) -> list[tuple[str, bool]]:
    """Capture (payload, clear_screen) pairs instead of writing the terminal."""
    writes: list[tuple[str, bool]] = []

    async def _fake_write(payload: str, clear_screen: bool = False, before_write: Any = None) -> None:
        if before_write is not None:
            before_write()
        writes.append((payload, clear_screen))

    monkeypatch.setattr(display_module, "write_scrollback_bulk", _fake_write)
    return writes


def test_ctrl_o_requests_transcript_toggle() -> None:
    calls: list[None] = []
    bindings = create_key_bindings(
        capture_clipboard_tag=lambda: None,
        request_toggle_transcript=lambda: calls.append(None),
    )

    binding = bindings.get_bindings_for_keys((Keys.ControlO,))[-1]
    binding.handler(cast(KeyPressEvent, SimpleNamespace()))

    assert calls == [None]


def test_compact_renderer_hides_sub_agent_body_and_expanded_restores_it() -> None:
    renderer = TUICommandRenderer()
    event = events.TaskStartEvent(
        session_id="child",
        model_id="test-model",
        sub_agent_state=SubAgentState(
            sub_agent_type="finder",
            sub_agent_desc="inspect replay",
            sub_agent_prompt="Read every relevant file",
        ),
    )

    with renderer.bulk_render_capture() as compact:
        renderer.display_task_start(event)
    assert compact.getvalue() == ""

    renderer.set_transcript_detail(Detail.FULL)
    renderer.reset_replay_state()
    with renderer.bulk_render_capture() as expanded:
        renderer.display_task_start(event)
    assert "inspect replay" in expanded.getvalue()
    assert "Read every relevant file" in expanded.getvalue()


def test_renderer_switches_task_metadata_between_compact_and_expanded() -> None:
    renderer = TUICommandRenderer()
    event = events.TaskMetadataEvent(
        session_id="main",
        metadata=TaskMetadataItem(
            main_agent=TaskMetadata(
                model_name="test-model",
                usage=Usage(input_tokens=30_000, cached_tokens=20_000, output_tokens=2_000),
                step_count=2,
                task_duration_s=18,
            )
        ),
    )

    with renderer.bulk_render_capture() as compact:
        renderer.display_task_metadata(event)
    assert "• test-model ↑10k ◎20k ↓2k" in compact.getvalue()
    assert "18s" not in compact.getvalue()
    assert "2 steps" not in compact.getvalue()

    renderer.set_transcript_detail(Detail.FULL)
    with renderer.bulk_render_capture() as expanded:
        renderer.display_task_metadata(event)
    assert "in 10k cache 20k out 2k" in expanded.getvalue()
    assert "2 steps" in expanded.getvalue()


def test_renderer_switches_error_detail_between_compact_and_expanded() -> None:
    renderer = TUICommandRenderer()
    event = events.ErrorEvent(
        session_id="main",
        error_message=(
            "Prompt cache break detected: likely server-side\n"
            "Cached tokens: 138,752 -> 2,560 (drop: 136,192)\n"
            "Report: /tmp/cache-break.txt"
        ),
        compact_message="Prompt cache break detected: likely server-side",
        can_retry=True,
    )

    with renderer.bulk_render_capture() as compact:
        renderer.display_error(event)
    assert "Prompt cache break detected: likely server-side" in compact.getvalue()
    assert "Cached tokens:" not in compact.getvalue()
    assert "Report:" not in compact.getvalue()

    renderer.set_transcript_detail(Detail.FULL)
    with renderer.bulk_render_capture() as expanded:
        renderer.display_error(event)
    assert "Cached tokens: 138,752 -> 2,560 (drop: 136,192)" in expanded.getvalue()
    assert "Report: /tmp/cache-break.txt" in expanded.getvalue()


def test_display_toggle_is_process_local(monkeypatch: Any) -> None:
    async def _test() -> None:
        patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        assert display.compact_transcript is True

        await display.consume_envelope(make_envelope(events.ToggleTranscriptDetailEvent(session_id="s1")))

        assert display.compact_transcript is False
        assert TUIDisplay().compact_transcript is True

    asyncio.run(_test())


def test_toggle_rerenders_tape_with_clear(monkeypatch: Any) -> None:
    async def _test() -> None:
        writes = patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()

        await display.consume_envelope(make_envelope(events.UserMessageEvent(session_id="s1", content="hello tape")))
        await display.consume_envelope(make_envelope(events.ToggleTranscriptDetailEvent(session_id="s1")))

        assert display.transcript_detail is Detail.FULL
        payload, clear_screen = writes[-1]
        assert clear_screen is True
        assert "hello tape" in payload

    asyncio.run(_test())


def test_refresh_rerenders_tape_without_toggling(monkeypatch: Any) -> None:
    async def _test() -> None:
        writes = patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()

        await display.consume_envelope(make_envelope(events.UserMessageEvent(session_id="s1", content="hello tape")))
        await display.consume_envelope(make_envelope(events.RefreshDisplayEvent(session_id="s1")))

        assert display.transcript_detail is Detail.COMPACT
        payload, clear_screen = writes[-1]
        assert clear_screen is True
        assert "hello tape" in payload

    asyncio.run(_test())


def test_warm_rebuild_matches_uncached_ansi_after_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("COLUMNS", raising=False)
    monkeypatch.delenv("KLAUDE_HYPERLINKS", raising=False)

    def normalize_link_ids(ansi: str) -> str:
        # Rich assigns fresh OSC 8 IDs on render. Keep the URL and framing in the comparison.
        return re.sub(r"\x1b\]8;id=\d+;", "\x1b]8;id=0;", ansi)

    async def _test() -> None:
        writes = patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        renderer = display._renderer
        renderer.console = Console(file=io.StringIO(), force_terminal=True, width=70, theme=renderer.themes.app_theme)
        renderer.console.push_theme(renderer.themes.markdown_theme)
        sid = "ansi-replay"
        text = events.AssistantTextDeltaEvent(
            session_id=sid, content="答复有 **粗体**。\n\n```python\nprint('你好')\n```\n"
        )
        user = events.UserMessageEvent(session_id=sid, content="请运行检查")
        result = events.ToolResultEvent(
            session_id=sid,
            tool_call_id="write",
            tool_name="Write",
            result="wrote notes",
            ui_extra=MarkdownDocUIExtra(file_path="notes.md", content="\n".join(f"- 第 {i} 行" for i in range(30))),
            status="success",
        )
        tape: list[events.ReplayEventUnion] = [
            user,
            events.TaskStartEvent(session_id=sid, model_id="test-model"),
            events.ToolCallEvent(
                session_id=sid, tool_call_id="write", tool_name="Write", arguments='{"file_path":"notes.md"}'
            ),
            result,
            events.AssistantTextStartEvent(session_id=sid),
            text,
            events.AssistantTextEndEvent(session_id=sid),
        ]
        await display.consume_envelope(
            make_envelope(events.ReplayHistoryEvent(session_id=sid, events=tape, updated_at=user.timestamp))
        )
        toggle = make_envelope(events.ToggleTranscriptDetailEvent(session_id=sid))
        refresh = make_envelope(events.RefreshDisplayEvent(session_id=sid))

        async def check_against_uncached() -> str:
            await display.consume_envelope(refresh)
            warm, clear = writes[-1]
            assert clear
            renderer.clear_replay_cache()
            await display.consume_envelope(refresh)
            uncached, clear = writes[-1]
            assert clear
            assert normalize_link_ids(uncached) == normalize_link_ids(warm)
            assert "\x1b[" in warm
            return warm

        await display.consume_envelope(toggle)
        original = await check_against_uncached()
        assert "你好" in original
        assert "第 29 行" in original

        renderer.console.width = 38
        narrow = await check_against_uncached()
        assert narrow != original

        renderer.set_theme("light")
        light = await check_against_uncached()
        assert light != narrow

        await display.consume_envelope(toggle)
        folded = await check_against_uncached()
        assert "第 29 行" not in folded
        await display.consume_envelope(make_envelope(events.ToggleDiffDetailEvent(session_id=sid)))
        unfolded = await check_against_uncached()
        assert "第 29 行" in unfolded

        text.content = "更新后的 **答复**。"
        updated = await check_against_uncached()
        assert "更新后的" in updated
        assert "你好" not in updated

        await display.consume_envelope(
            make_envelope(events.UserMessageRetractedEvent(session_id=sid, content=user.content))
        )
        await display.consume_envelope(toggle)
        assert "更新后的" not in writes[-1][0]
        assert "请运行检查" not in writes[-1][0]

    asyncio.run(_test())
