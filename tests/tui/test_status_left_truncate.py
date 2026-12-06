from __future__ import annotations

import io

from rich.cells import cell_len
from rich.console import Console
from rich.text import Text

from klaude_code.protocol.models import Usage
from klaude_code.tui.components.rich.status import StackedStatusText, truncate_right
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme
from klaude_code.tui.machine import SpinnerStatusState


def test_truncate_right_noop_when_fits() -> None:
    console = Console()
    text = Text("abc")
    result = truncate_right(text, 3, console=console)
    assert result.plain == "abc"


def test_truncate_right_keeps_prefix_with_ellipsis() -> None:
    console = Console()
    text = Text("abcdef")
    result = truncate_right(text, 4, console=console)
    assert result.plain == "abc…"


def test_truncate_right_uses_cell_width_for_wide_chars() -> None:
    console = Console()
    text = Text("你好世界")
    result = truncate_right(text, 5, console=console)
    assert result.plain == "你好…"


def test_truncate_right_tiny_width_returns_ellipsis_only() -> None:
    console = Console()
    text = Text("abcdef")
    result = truncate_right(text, 1, console=console)
    assert result.plain == "…"


def test_stacked_status_renders_status_and_metadata_lines() -> None:
    console = Console(file=io.StringIO(), force_terminal=True, width=120, theme=get_theme().app_theme)
    status = StackedStatusText(
        metadata_text=Text("95.1%", style=ThemeKey.METADATA_DIM),
        status_lines=(Text("Loading…", style=ThemeKey.STATUS_TEXT),),
    )
    lines = console.render_lines(status, console.options.update(no_wrap=True, overflow="ellipsis"), pad=False)
    assert len(lines) == 2

    first_line = "".join(segment.text for segment in lines[0] if segment.text)
    second_line = "".join(segment.text for segment in lines[1] if segment.text)

    assert "Loading…" in first_line
    assert second_line == "95.1%"


def test_metadata_line_narrows_tokens_when_full_does_not_fit() -> None:
    state = SpinnerStatusState()
    state.set_context_usage(
        Usage(
            input_tokens=300_000,
            cached_tokens=200_000,
            output_tokens=120_000,
            reasoning_tokens=20_000,
            context_size=460_000,
            context_limit=900_000,
            max_tokens=100_000,
        )
    )
    right_text = state.get_right_text()
    assert right_text is not None

    narrow_plain = right_text.render(narrow=True).plain
    full_plain = right_text.plain
    assert cell_len(narrow_plain) < cell_len(full_plain)

    width = cell_len(narrow_plain)
    console = Console(file=io.StringIO(), force_terminal=True, width=width, theme=get_theme().app_theme)
    status = StackedStatusText(metadata_text=right_text, status_lines=(Text("Loading…", style=ThemeKey.STATUS_TEXT),))
    lines = console.render_lines(
        status,
        console.options.update(no_wrap=True, overflow="ellipsis", max_width=width),
        pad=False,
    )

    last_line = "".join(segment.text for segment in lines[-1] if segment.text)
    assert last_line == narrow_plain
    assert "↑" in last_line


def test_metadata_line_avoids_narrowing_when_full_still_fits() -> None:
    state = SpinnerStatusState()
    state.set_context_usage(
        Usage(
            input_tokens=10_000,
            cached_tokens=0,
            output_tokens=5_000,
            reasoning_tokens=0,
        )
    )
    right_text = state.get_right_text()
    assert right_text is not None

    full_plain = right_text.plain
    narrow_plain = right_text.render(narrow=True).plain
    assert cell_len(narrow_plain) < cell_len(full_plain)

    width = cell_len(full_plain) + 1
    console = Console(file=io.StringIO(), force_terminal=True, width=width, theme=get_theme().app_theme)
    status = StackedStatusText(metadata_text=right_text, status_lines=(Text("Loading…", style=ThemeKey.STATUS_TEXT),))
    lines = console.render_lines(
        status,
        console.options.update(no_wrap=True, overflow="ellipsis", max_width=width),
        pad=False,
    )

    last_line = "".join(segment.text for segment in lines[-1] if segment.text)
    assert last_line == full_plain
