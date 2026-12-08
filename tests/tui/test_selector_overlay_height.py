# pyright: reportPrivateUsage=false
from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from klaude_code.tui.terminal.selector import SelectItem, SelectOverlay, overlay_list_cap


def _build_overlay(
    *,
    list_height: int = 20,
    get_reserved_rows: Callable[[], int] | None = None,
) -> SelectOverlay[str]:
    overlay = SelectOverlay[str](list_height=list_height, get_reserved_rows=get_reserved_rows)
    items = [SelectItem(title=[("class:msg", f"item {i}\n")], value=str(i), search_text=f"item {i}") for i in range(30)]
    overlay.set_content(message="Select a model:", items=items)
    return overlay


def _list_height(overlay: SelectOverlay[str], *, rows: int, columns: int = 80) -> int:
    assert overlay._list_window is not None
    assert callable(overlay._list_window.height)
    height = cast("Callable[[], int]", overlay._list_window.height)
    app = SimpleNamespace(output=SimpleNamespace(get_size=lambda: SimpleNamespace(rows=rows, columns=columns)))
    with patch("klaude_code.tui.terminal.selector.get_app", return_value=app):
        return height()


def test_overlay_list_uses_configured_height_on_tall_terminal() -> None:
    overlay = _build_overlay(list_height=20)

    assert _list_height(overlay, rows=40) == 20


def test_overlay_list_shrinks_on_short_terminal() -> None:
    overlay = _build_overlay(list_height=20)

    # Overlay chrome (frame 2 + header 1 + search 1) plus the fallback host
    # rows (3) leaves 15 - 7 = 8 rows for the list.
    assert _list_height(overlay, rows=15) == 8


def test_overlay_list_floors_at_one_row_on_tiny_terminal() -> None:
    overlay = _build_overlay(list_height=20)

    # A fixed lower bound here would push the enclosing HSplit past the
    # screen height and prompt_toolkit would render "Window too small...".
    assert _list_height(overlay, rows=6) == 1


def test_overlay_list_subtracts_host_reserved_rows() -> None:
    overlay = _build_overlay(list_height=20, get_reserved_rows=lambda: 10)

    # 20 rows - chrome 4 - host 10 = 6 rows for the list.
    assert _list_height(overlay, rows=20) == 6


def testoverlay_list_cap_ignores_unknown_terminal_size() -> None:
    assert overlay_list_cap(configured_height=20, terminal_rows=0, overhead_rows=7) == 20
    assert overlay_list_cap(configured_height=20, terminal_rows=30, overhead_rows=7) == 20
    assert overlay_list_cap(configured_height=20, terminal_rows=12, overhead_rows=7) == 5
    assert overlay_list_cap(configured_height=20, terminal_rows=5, overhead_rows=7) == 1


def test_overlay_preview_switches_layout_by_terminal_size_and_scrolls() -> None:
    from prompt_toolkit.formatted_text import to_formatted_text
    from prompt_toolkit.layout.controls import FormattedTextControl

    from klaude_code.tui.terminal.selector import PreviewContent

    def _preview(value: str, _width: int) -> PreviewContent:
        return PreviewContent(
            header=[("class:accent.cyan bold", value)],
            lines=[[("class:preview_content", f"{value} line {i}")] for i in range(1, 31)],
        )

    overlay = SelectOverlay[str](list_height=20, preview_renderer=_preview)
    items = [
        SelectItem(title=[("class:msg", f"item {i}\n")], value=f"item-{i}", search_text=f"item {i}") for i in range(3)
    ]
    overlay.set_content(message="Select:", items=items)

    def _with_size(columns: int, rows: int) -> SimpleNamespace:
        return SimpleNamespace(output=SimpleNamespace(get_size=lambda: SimpleNamespace(rows=rows, columns=columns)))

    with patch("klaude_code.tui.terminal.selector.get_app", return_value=_with_size(110, 30)):
        assert overlay._preview_layout_mode() == "side"
        assert overlay._preview_scroll == 0
        overlay._scroll_preview(+1)
        assert overlay._preview_scroll > 0
        assert overlay._preview_body_window is not None
        control = overlay._preview_body_window.content
        assert isinstance(control, FormattedTextControl)
        control._fragment_cache.clear()
        rendered = "".join(text for _style, text, *_ in to_formatted_text(control.text))
        assert f"item-0 line {overlay._preview_scroll + 1}" in rendered

    with patch("klaude_code.tui.terminal.selector.get_app", return_value=_with_size(64, 24)):
        assert overlay._preview_layout_mode() == "bottom"

    with patch("klaude_code.tui.terminal.selector.get_app", return_value=_with_size(50, 10)):
        assert overlay._preview_layout_mode() == "none"
