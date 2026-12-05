# pyright: reportPrivateUsage=false
from __future__ import annotations

from prompt_toolkit.layout.controls import FormattedTextControl

from klaude_code.protocol.model_catalog import ModelCatalogEntry
from klaude_code.tui.terminal.model_selector import ModelSelectOverlay
from klaude_code.tui.terminal.selector import SelectItem, SelectOverlay, _trim_trailing_newline


def _render_and_scroll(overlay: SelectOverlay[str] | ModelSelectOverlay, *, width: int = 80, height: int = 10) -> int:
    window = overlay._list_window
    assert window is not None
    control = window.content
    assert isinstance(control, FormattedTextControl)
    control._content_cache.clear()
    control._fragment_cache.clear()
    content = control.create_content(width, height)
    window._scroll(content, width, height)
    assert content.cursor_position is not None
    return content.cursor_position.y - window.vertical_scroll


def test_select_overlays_use_centered_scroll_offsets() -> None:
    select_overlay = SelectOverlay[str](use_search_filter=False)
    assert select_overlay._list_window is not None
    assert select_overlay._list_window.scroll_offsets.top >= 100
    assert select_overlay._list_window.scroll_offsets.bottom >= 100
    assert select_overlay._list_window.allow_scroll_beyond_bottom() is False

    model_overlay = ModelSelectOverlay()
    assert model_overlay._list_window is not None
    assert model_overlay._list_window.scroll_offsets.top >= 100
    assert model_overlay._list_window.scroll_offsets.bottom >= 100
    assert model_overlay._list_window.allow_scroll_beyond_bottom() is False


def test_select_overlay_centers_pointed_item_in_long_list() -> None:
    items = [
        SelectItem(title=[("class:msg", f"item-{i}\n")], value=f"v{i}", search_text=f"item-{i}") for i in range(20)
    ]
    overlay = SelectOverlay[str](use_search_filter=False, list_height=10)
    overlay.set_content(message="Pick", items=items)

    # Walk down and back up: middle items stay centered at row 4 of 0..9.
    rows_down: list[int] = []
    for idx in range(20):
        overlay._pointed_at = idx
        rows_down.append(_render_and_scroll(overlay, height=10))

    assert rows_down == [0, 1, 2, 3, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 5, 6, 7, 8, 9]
    assert overlay._list_window is not None
    assert overlay._list_window.vertical_scroll == 10

    rows_up: list[int] = []
    for idx in range(18, -1, -1):
        overlay._pointed_at = idx
        rows_up.append(_render_and_scroll(overlay, height=10))

    assert rows_up == [8, 7, 6, 5, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 4, 3, 2, 1, 0]
    assert overlay._list_window.vertical_scroll == 0


def test_select_overlay_short_list_does_not_scroll_or_reveal_blank_row() -> None:
    items = [SelectItem(title=[("class:msg", f"item-{i}\n")], value=f"v{i}", search_text=f"item-{i}") for i in range(5)]
    overlay = SelectOverlay[str](use_search_filter=False, list_height=8)
    overlay.set_content(message="Pick", items=items)

    for idx in range(5):
        overlay._pointed_at = idx
        row_in_view = _render_and_scroll(overlay, height=5)
        assert overlay._list_window is not None
        assert overlay._list_window.vertical_scroll == 0
        assert row_in_view == idx


def test_model_select_overlay_centers_and_keeps_header_visible_on_wrap() -> None:
    models = [
        ModelCatalogEntry(
            selector=f"model-{i}@openai",
            model_name=f"model-{i}",
            model_id=f"model-{i}",
            provider="openai",
        )
        for i in range(20)
    ]
    overlay = ModelSelectOverlay(list_height=10)
    overlay.set_content(models=models, initial_selector="model-10@openai")

    # Initial middle selection is immediately centered without scrolling manually.
    row_in_view = _render_and_scroll(overlay, height=10)
    assert row_in_view == 4

    # Jump to bottom then wrap back to first selectable item (index 1, after provider header at 0).
    overlay._pointed_at = len(overlay._items) - 1
    _render_and_scroll(overlay, height=10)
    overlay._pointed_at = 1
    row_after_wrap = _render_and_scroll(overlay, height=10)
    assert overlay._list_window is not None
    assert overlay._list_window.vertical_scroll == 0
    assert row_after_wrap == 1


def test_trim_trailing_newline() -> None:
    assert _trim_trailing_newline([("class:msg", "a\n"), ("class:meta", "\n")]) == [("class:msg", "a\n")]
    assert _trim_trailing_newline([("class:msg", "a\n")]) == [("class:msg", "a")]
    assert _trim_trailing_newline([("class:msg", "a")]) == [("class:msg", "a")]
    assert _trim_trailing_newline([]) == []
