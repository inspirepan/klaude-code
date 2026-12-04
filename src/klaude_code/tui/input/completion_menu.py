from __future__ import annotations

import re

import prompt_toolkit.layout.menus as pt_menus
from prompt_toolkit.application.current import get_app
from prompt_toolkit.completion import Completion
from prompt_toolkit.data_structures import Point
from prompt_toolkit.formatted_text import StyleAndTextTuples, to_formatted_text
from prompt_toolkit.layout.containers import Container, FloatContainer, Window
from prompt_toolkit.layout.controls import UIContent
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.utils import get_cwidth

from klaude_code.tui.layout import GUTTER_WIDTH, L0_CONTENT_PAD

COMPLETION_TRUNCATION_SYMBOL = "…"
_MENU_PREFIX_WIDTH = GUTTER_WIDTH
_PRINTABLE_ASCII_RUNS = re.compile(r"[ -~]+|[^ -~]+")


def _cell_width(text: str) -> int:
    return len(text) if text.isascii() and text.isprintable() else get_cwidth(text)


def _fragment_width(fragments: StyleAndTextTuples) -> int:
    return sum(_cell_width(text) for style, text, *_ in fragments if "[ZeroWidthEscape]" not in style)


def _prefix_length(text: str, width: int) -> tuple[int, int]:
    for run in _PRINTABLE_ASCII_RUNS.finditer(text):
        value = run[0]
        if value.isascii() and value.isprintable():
            if len(value) > width:
                return run.start() + width, 0
            width -= len(value)
        else:
            for index, char in enumerate(value, start=run.start()):
                char_width = get_cwidth(char)
                if char_width > width:
                    return index, width
                width -= char_width
    return len(text), width


def customize_completion_menus(container: Container) -> None:
    """Apply Klaude-specific completion menu positioning and rendering."""

    _left_align_completion_menus(container)
    _patch_completion_menu_controls(container)


def remove_completion_menu_floats(container: Container) -> None:
    """Remove prompt_toolkit's built-in completion floats.

    The REPL renders completions in its own bottom panel so the menu can live
    below the input frame instead of inside the prompt window.
    """

    if isinstance(container, FloatContainer):
        container.floats = [
            flt
            for flt in container.floats
            if not isinstance(flt.content, (CompletionsMenu, MultiColumnCompletionsMenu))
        ]

    for child in container.get_children():
        remove_completion_menu_floats(child)


def _trim_formatted_text_with_ellipsis(
    formatted_text: StyleAndTextTuples,
    max_width: int,
) -> tuple[StyleAndTextTuples, int]:
    """Trim completion text and use a single unicode ellipsis on overflow."""

    width = _fragment_width(formatted_text)
    if width <= max_width:
        return formatted_text, width

    if max_width <= 0:
        return [], 0

    ellipsis_width = get_cwidth(COMPLETION_TRUNCATION_SYMBOL)
    remaining_width = max(0, max_width - ellipsis_width)
    result: StyleAndTextTuples = []

    for item in formatted_text:
        text = item[1]
        if not text:
            continue
        span_width = _cell_width(text)
        if span_width <= remaining_width:
            result.append(item)
            remaining_width -= span_width
        else:
            length, remaining_width = _prefix_length(text, remaining_width)
            if length:
                if len(item) == 3:
                    result.append((item[0], text[:length], item[2]))  # ty: ignore[index-out-of-bounds]
                else:
                    result.append((item[0], text[:length]))
            break

    result.append(("", COMPLETION_TRUNCATION_SYMBOL))
    used_width = max_width - remaining_width
    return result, used_width


def _left_align_completion_menus(container: Container) -> None:
    """Force completion menus to render at column 0."""

    if isinstance(container, FloatContainer):
        for flt in container.floats:
            if isinstance(flt.content, (CompletionsMenu, MultiColumnCompletionsMenu)):
                flt.xcursor = False
                flt.left = 0

    for child in container.get_children():
        _left_align_completion_menus(child)


def _patch_completion_menu_controls(container: Container) -> None:
    """Replace prompt_toolkit completion menu controls with customized versions."""

    if isinstance(container, Window):
        content = container.content
        if isinstance(content, pt_menus.CompletionsMenuControl) and not isinstance(
            content, _KlaudeCompletionsMenuControl
        ):
            container.content = _KlaudeCompletionsMenuControl()

    for child in container.get_children():
        _patch_completion_menu_controls(child)


_DIM_FRAGMENT_CLASSES = (
    "class:meta",
    "class:skill.project",
    "class:skill.user",
    "class:skill.system",
)


def _strip_dim_fg(fragments: StyleAndTextTuples) -> StyleAndTextTuples:
    """Strip dim/accent class tokens so the selection foreground takes effect."""

    result: StyleAndTextTuples = []
    for item in fragments:
        style = item[0]
        for cls in _DIM_FRAGMENT_CLASSES:
            if cls in style:
                style = style.replace(cls, "")
        style = " ".join(style.split())
        if len(item) >= 3:
            result.append((style, item[1], item[2]))  # ty: ignore[index-out-of-bounds]
        else:
            result.append((style, item[1]))
    return result


def build_completion_panel_fragments(
    completions: list[Completion],
    *,
    selected_index: int | None,
    width: int,
    max_height: int,
) -> StyleAndTextTuples:
    """Render completions for the REPL bottom panel."""

    if max_height <= 0:
        return []
    if not completions:
        return [("class:meta", f"{L0_CONTENT_PAD}no match")]

    selected = selected_index or 0
    selected = max(0, min(selected, len(completions) - 1))
    height = min(max_height, len(completions))

    start = 0
    if selected >= height:
        start = min(selected - height + 1, len(completions) - height)
    visible = completions[start : start + height]

    display_width = min(
        max(20, max(_fragment_width(completion.display) for completion in visible) + _MENU_PREFIX_WIDTH + 1),
        max(1, width),
    )
    meta_width = max(0, width - display_width)

    fragments: StyleAndTextTuples = []
    for offset, completion in enumerate(visible):
        if offset:
            fragments.append(("", "\n"))

        index = start + offset
        is_current = index == selected
        item_style = f"class:completion-menu.completion.current {completion.style} {completion.selected_style}"
        meta_style = "class:completion-menu.meta.completion.current"
        prefix = "→ "
        if not is_current:
            item_style = "class:completion-menu.completion " + completion.style
            meta_style = "class:completion-menu.meta.completion"
            prefix = L0_CONTENT_PAD

        text, text_width = _trim_formatted_text_with_ellipsis(completion.display, display_width - _MENU_PREFIX_WIDTH)
        if is_current:
            text = _strip_dim_fg(text)
        padding = " " * max(0, display_width - _MENU_PREFIX_WIDTH - text_width)
        fragments.extend(to_formatted_text([("", prefix), *text, ("", padding)], style=item_style))

        if meta_width > 1 and _fragment_width(completion.display_meta) > 0:
            meta, meta_text_width = _trim_formatted_text_with_ellipsis(completion.display_meta, meta_width - 1)
            meta_padding = " " * max(0, meta_width - 1 - meta_text_width)
            fragments.extend(to_formatted_text([("", " "), *meta, ("", meta_padding)], style=meta_style))

    return fragments


class _KlaudeCompletionsMenuControl(pt_menus.CompletionsMenuControl):
    """CompletionsMenuControl with stable 2-char left prefix."""

    _PREFIX_WIDTH = GUTTER_WIDTH

    def _get_menu_width(self, max_width: int, complete_state: pt_menus.CompletionState) -> int:  # pyright: ignore[reportPrivateImportUsage]
        """Return the width of the main column."""

        return min(
            max_width,
            max(
                self.MIN_WIDTH,
                max(get_cwidth(c.display_text) for c in complete_state.completions) + 3,
            ),
        )

    def create_content(self, width: int, height: int) -> UIContent:
        complete_state = get_app().current_buffer.complete_state
        if complete_state:
            completions = complete_state.completions
            index = complete_state.complete_index

            menu_width = self._get_menu_width(width, complete_state)
            menu_meta_width = self._get_menu_meta_width(width - menu_width, complete_state)
            show_meta = self._show_meta(complete_state)

            def get_line(i: int) -> StyleAndTextTuples:
                completion = completions[i]
                is_current_completion = i == index

                result = self._get_menu_item_fragments_with_cursor(
                    completion,
                    is_current_completion,
                    menu_width,
                    space_after=True,
                )
                if show_meta:
                    result += self._get_menu_item_meta_fragments(
                        completion,
                        is_current_completion,
                        menu_meta_width,
                    )
                return result

            return UIContent(
                get_line=get_line,
                cursor_position=Point(x=0, y=index or 0),
                line_count=len(completions),
            )

        return UIContent()

    def _get_menu_item_fragments_with_cursor(
        self,
        completion: Completion,
        is_current_completion: bool,
        width: int,
        *,
        space_after: bool = False,
    ) -> StyleAndTextTuples:
        if is_current_completion:
            style_str = f"class:completion-menu.completion.current {completion.style} {completion.selected_style}"
            prefix = "→ "
        else:
            style_str = "class:completion-menu.completion " + completion.style
            prefix = "  "

        max_text_width = width - self._PREFIX_WIDTH - (1 if space_after else 0)
        text, text_width = _trim_formatted_text_with_ellipsis(completion.display, max_text_width)
        padding = " " * (width - self._PREFIX_WIDTH - text_width)

        if is_current_completion:
            text = _strip_dim_fg(text)

        return to_formatted_text(
            [("", prefix), *text, ("", padding)],
            style=style_str,
        )

    def _get_menu_item_meta_fragments(
        self,
        completion: Completion,
        is_current_completion: bool,
        width: int,
    ) -> StyleAndTextTuples:
        if is_current_completion:
            style_str = "class:completion-menu.meta.completion.current"
        else:
            style_str = "class:completion-menu.meta.completion"

        text, text_width = _trim_formatted_text_with_ellipsis(completion.display_meta, width - 2)
        padding = " " * (width - 1 - text_width)
        return to_formatted_text(
            [("", " "), *text, ("", padding)],
            style=style_str,
        )
