import asyncio
from typing import Literal

import pytest
from rich.console import Console

from klaude_code.protocol import events, tools
from klaude_code.protocol.models import ImageUIExtra, ReadPreviewLine, ReadPreviewUIExtra, ToolResultUIExtra
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.components.tools import TOOL_SUBJECT_INDENT, render_read_preview, render_tool_result
from klaude_code.tui.display import TUIDisplay
from klaude_code.tui.transcript_detail import Detail

from .test_transcript_toggle import make_envelope, patch_scrollback_writes


def _event(
    result: str, *, ui_extra: ToolResultUIExtra | None = None, status: Literal["success", "error"] = "success"
) -> events.ToolResultEvent:
    return events.ToolResultEvent(
        session_id="main", tool_call_id="read-1", tool_name=tools.READ, result=result, status=status, ui_extra=ui_extra
    )


def _full_output(event: events.ToolResultEvent, *, max_lines: int = 10) -> list[str]:
    renderable = render_tool_result(event, detail=Detail.FULL, max_lines=max_lines)
    assert renderable is not None
    console = Console(width=100, force_terminal=False, theme=get_theme().app_theme)
    with console.capture() as captured:
        console.print(renderable)
    return [line.rstrip() for line in captured.get().splitlines()]


def test_render_read_preview_uses_unified_more_lines_indicator() -> None:
    rendered = render_read_preview(
        ReadPreviewUIExtra(
            lines=[
                ReadPreviewLine(line_no=10, content="alpha"),
                ReadPreviewLine(line_no=11, content="beta"),
            ],
            remaining_lines=3,
        )
    )

    console = Console(width=80, force_terminal=False)
    lines = console.render_lines(rendered, console.options, pad=False)
    plain = ["".join(segment.text for segment in line if not segment.control).rstrip() for line in lines]

    assert plain == ["  10 alpha", "  11 beta", "   … (3 more lines)"]


def test_render_read_preview_truncates_long_line_with_ellipsis() -> None:
    rendered = render_read_preview(
        ReadPreviewUIExtra(
            lines=[ReadPreviewLine(line_no=1, content="x" * 40)],
            remaining_lines=0,
        )
    )

    console = Console(width=20, force_terminal=False)
    lines = console.render_lines(rendered, console.options, pad=False)
    plain = ["".join(segment.text for segment in line if not segment.control).rstrip() for line in lines]

    assert plain == ["   1 xxxxxxxxxxxxxx…"]


def test_render_read_preview_keeps_more_lines_indicator_on_one_line() -> None:
    rendered = render_read_preview(
        ReadPreviewUIExtra(
            lines=[ReadPreviewLine(line_no=1, content="abcdefghij")],
            remaining_lines=123,
        )
    )

    console = Console(width=10, force_terminal=False)
    lines = console.render_lines(rendered, console.options, pad=False)
    plain = ["".join(segment.text for segment in line if not segment.control).rstrip() for line in lines]

    assert len(plain) == 2
    assert plain[1].startswith("   …")
    assert plain[1].endswith("…")


def test_full_plain_read_keeps_source_numbers_and_distinguishes_tool_pagination() -> None:
    event = _event(
        " 99999→  first\n100000→\n100001→second\n100002→last\n"
        "… (37 more lines truncated due to 4 line limit, file has 100039 lines total, next_offset=100003)"
    )
    assert render_tool_result(event, detail=Detail.COMPACT) is None
    lines = _full_output(event, max_lines=2)
    indent = " " * TOOL_SUBJECT_INDENT
    assert lines[:3] == [indent + " 99999   first", indent + "100000", indent + "     … (2 more lines)"]
    assert lines[3].startswith(indent + "Read tool: 37 more lines truncated")
    assert "continue with offset 100003" in " ".join(" ".join(lines[3:]).split())


def test_full_read_prefers_captured_body_and_falls_back_to_existing_preview() -> None:
    lines = _full_output(_event('<file path="demo.txt">\nalpha\n  beta\n</file>'))
    assert [line.strip() for line in lines] == ["1 alpha", "2   beta"]
    preview = ReadPreviewUIExtra(lines=[ReadPreviewLine(line_no=20, content="prior UI preview")], remaining_lines=2)
    lines = _full_output(_event("    20→captured result", ui_extra=preview))
    assert [line.strip() for line in lines] == ["20 captured result"]
    fallback_lines = _full_output(_event("", ui_extra=preview))
    assert [line.strip() for line in fallback_lines] == ["20 prior UI preview", "… (2 more lines)"]


def test_full_read_handles_empty_image_and_errors() -> None:
    assert _full_output(_event(""))[0].strip() == "(empty file)"
    reminder = _event("<system-reminder>Warning: The file has 0 lines.</system-reminder>")
    assert _full_output(reminder)[0].strip() == "Warning: The file has 0 lines."
    assert render_tool_result(_event("[image] photo.png (12KB)"), detail=Detail.FULL) is None
    image = _event("text metadata", ui_extra=ImageUIExtra(file_path="/tmp/img.png"))
    assert render_tool_result(image, detail=Detail.FULL) is None
    assert _full_output(_event("file missing", status="error"))[0].strip() == "file missing"


def test_ctrl_o_replays_captured_read_preview(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        writes = patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        try:
            await display.consume_envelope(make_envelope(events.TaskStartEvent(session_id="main")))
            event = _event("     1→preview sentinel")
            await display.consume_envelope(make_envelope(event))
            assert all("preview sentinel" not in output for output, _ in writes)
            await display.consume_envelope(make_envelope(events.ToggleTranscriptDetailEvent(session_id="main")))
            output, cleared = writes[-1]
            assert cleared and "1 preview sentinel" in output
            await display.consume_envelope(make_envelope(events.ToggleTranscriptDetailEvent(session_id="main")))
            output, cleared = writes[-1]
            assert cleared and "preview sentinel" not in output
        finally:
            await display.stop()

    asyncio.run(run())
