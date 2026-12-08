from __future__ import annotations

import contextlib
import shutil
import sys
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from functools import partial
from threading import Event
from typing import Any, Literal, cast

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Always, Condition
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    ConditionalContainer,
    DynamicContainer,
    Float,
    FloatContainer,
    HSplit,
    Layout,
    VSplit,
    Window,
)
from prompt_toolkit.layout.containers import Container, ScrollOffsets
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.styles import merge_styles
from prompt_toolkit.styles.base import BaseStyle
from prompt_toolkit.utils import get_cwidth

from klaude_code.tui.input.pt_theme import get_base_style
from klaude_code.tui.terminal.modal import create_modal_application, run_modal

type ItemStyleTransform = Callable[[list[tuple[str, str]], int, int], list[tuple[str, str]]]


@dataclass(frozen=True, slots=True)
class PreviewContent:
    """Rendered preview for the currently highlighted selector item."""

    header: list[tuple[str, str]]
    lines: list[list[tuple[str, str]]]


type PreviewRenderer[T] = Callable[[T, int], PreviewContent | None]

_SIDE_PREVIEW_MIN_INNER_WIDTH = 76
_BOTTOM_PREVIEW_MIN_ROWS = 8
_SPLIT_DIVIDER_WIDTH = 3  # " │ "

# Rows reserved above the list for picker chrome (top spacer, header, search
# input) plus a small buffer for caller-printed content (errors, hints). Keeps
# the picker from consuming the full terminal height.
_LIST_RESERVED_ROWS = 10
_LIST_MIN_ROWS = 8

# Large symmetric scroll offsets keep the pointed row vertically centered in
# the list viewport across the middle of long lists while naturally settling at
# the top/bottom edges when paired with ``allow_scroll_beyond_bottom=False``.
CENTERED_SCROLL_OFFSETS = ScrollOffsets(top=999, bottom=999)


def trim_trailing_newline(tokens: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Drop one trailing newline so FormattedTextControl does not add a phantom blank row."""
    for idx in range(len(tokens) - 1, -1, -1):
        style, text = tokens[idx]
        if not text:
            continue
        if not text.endswith("\n"):
            return tokens
        trimmed = text[:-1]
        if trimmed:
            return [*tokens[:idx], (style, trimmed), *tokens[idx + 1 :]]
        return [*tokens[:idx], *tokens[idx + 1 :]]
    return tokens


def _list_max_height() -> Dimension:
    """Compute the list window's max height based on current terminal size."""

    rows = shutil.get_terminal_size((80, 24)).lines
    preferred = max(_LIST_MIN_ROWS, rows - _LIST_RESERVED_ROWS)
    return Dimension(max=min(preferred, max(1, rows - 4)))


@dataclass(frozen=True, slots=True)
class SelectItem[T]:
    """One selectable item for terminal selection UI."""

    title: list[tuple[str, str]]
    value: T | None
    search_text: str
    summary: str | None = None
    selectable: bool = True
    markdown: str | None = None
    exact_label: str | None = None
    fallback_labels: tuple[str, ...] = ()

    @property
    def is_header(self) -> bool:
        return not self.selectable and self.value is None


@dataclass(frozen=True, slots=True)
class QuestionSelectResult[T]:
    selected_values: list[T]
    input_text: str


@dataclass(frozen=True, slots=True)
class QuestionPrompt[T]:
    header: str
    message: str
    items: list[SelectItem[T]]
    multi_select: bool
    input_placeholder: str = "Type something."
    other_value: T | None = None


# ---------------------------------------------------------------------------
# Shared helpers for select_one() and SelectOverlay
# ---------------------------------------------------------------------------


def _restyle_title(title: list[tuple[str, str]], cls: str) -> list[tuple[str, str]]:
    """Re-apply a style class while keeping existing style tokens.

    This is used to highlight the currently-pointed item. We want to:
    - preserve explicit colors (e.g. ``class:meta``) defined by callers
    - preserve existing classes (e.g. `class:msg`, `class:meta`) so their
      non-color attributes remain in effect
    - preserve text attributes like bold/italic/dim
    """

    keep_attrs = {"bold", "italic", "underline", "reverse", "blink", "strike"}
    restyled: list[tuple[str, str]] = []
    for old_style, text in title:
        tokens = old_style.split()
        attrs = [tok for tok in tokens if tok in keep_attrs]
        style_tokens = [tok for tok in tokens if tok not in keep_attrs]

        if cls in style_tokens:
            style_tokens = [tok for tok in style_tokens if tok != cls]

        # Place the highlight class first, so existing per-token styles (classes
        # or explicit fg/bg) keep their precedence. This prevents highlight from
        # accidentally overriding caller-defined colors.
        combined = [cls, *style_tokens, *attrs]
        style = " ".join(tok for tok in combined if tok)
        restyled.append((style, text))
    return restyled


def _indent_multiline_tokens(
    tokens: list[tuple[str, str]],
    indent: str,
    *,
    indent_style: str = "class:text",
) -> list[tuple[str, str]]:
    """Indent continuation lines inside formatted tokens.

    This is needed when an item's title contains embedded newlines. The selector
    prefixes each *item* with the pointer padding, but continuation lines inside
    a single item would otherwise start at column 0.
    """
    if not tokens or all("\n" not in text for _style, text in tokens):
        return tokens

    def _has_non_newline_text(s: str) -> bool:
        return bool(s.replace("\n", ""))

    has_text_after_token: list[bool] = [False] * len(tokens)
    remaining = False
    for i in range(len(tokens) - 1, -1, -1):
        has_text_after_token[i] = remaining
        remaining = remaining or _has_non_newline_text(tokens[i][1])

    out: list[tuple[str, str]] = []
    for token_index, (style, text) in enumerate(tokens):
        if "\n" not in text:
            out.append((style, text))
            continue

        parts = text.split("\n")
        for part_index, part in enumerate(parts):
            if part:
                out.append((style, part))

            # If this was a newline, re-add it.
            if part_index < len(parts) - 1:
                out.append((style, "\n"))

                # Only indent when there is more text remaining within this item.
                has_text_later_in_token = any(p for p in parts[part_index + 1 :])
                if has_text_later_in_token or has_text_after_token[token_index]:
                    out.append((indent_style, indent))

    return out


def _normalize_search_key(value: str) -> str:
    """Normalize a search key for loose matching.

    This enables aliases like:
    - gpt52 -> gpt-5.2
    - gpt5.2 -> gpt-5.2

    Strategy: case-fold + keep only alphanumeric characters.
    """

    return "".join(ch for ch in value.casefold() if ch.isalnum())


def _matches_search_component(haystack: str, needle: str) -> bool:
    component = needle.casefold().strip()
    if not component:
        return False
    if component in haystack:
        return True

    component_norm = _normalize_search_key(component)
    if not component_norm:
        return False
    return component_norm in _normalize_search_key(haystack)


def _extract_selector_parts(search_text: str) -> tuple[str, str] | None:
    selector = search_text.split(None, 1)[0].strip()
    if "@" not in selector:
        return None

    model_name, provider_name = selector.rsplit("@", 1)
    model_name = model_name.strip()
    provider_name = provider_name.strip()
    if not model_name or not provider_name:
        return None
    return model_name, provider_name


def _matches_generic_search(haystack: str, needle: str) -> bool:
    if needle in haystack:
        return True

    needle_norm = _normalize_search_key(needle)
    if not needle_norm:
        return False
    return needle_norm in _normalize_search_key(haystack)


def matches_search_token(search_text: str, token: str) -> bool:
    haystack = search_text.casefold()
    normalized_token = token.casefold().strip()
    if not normalized_token:
        return False

    if "@" in normalized_token:
        left, right = normalized_token.rsplit("@", 1)
        if left.strip() and right.strip():
            selector_parts = _extract_selector_parts(search_text)
            if selector_parts is None:
                return False

            model_name, provider_name = selector_parts
            return _matches_search_component(model_name, left) and _matches_search_component(provider_name, right)

    return _matches_generic_search(haystack, normalized_token)


def filter_items[T](
    items: list[SelectItem[T]],
    filter_text: str,
    match_token: Callable[[str, str], bool] = matches_search_token,
) -> tuple[list[int], bool]:
    """Return visible item indices and whether any matched the filter."""
    if not items:
        return [], True
    if not filter_text:
        return list(range(len(items))), True

    tokens = filter_text.split()
    if not tokens:
        return list(range(len(items))), True

    label_query = filter_text.casefold().split() if "@" not in filter_text else None

    # A full display label can overlap a raw ID; include every exact label match.
    matched_items = [
        i
        for i, it in enumerate(items)
        if not it.is_header
        and (
            all(match_token(it.search_text, token) for token in tokens)
            or (it.exact_label is not None and it.exact_label.casefold().split() == label_query)
        )
    ]
    if not matched_items:
        # Only try loose label matches when there are no primary matches.
        matched_items = [
            i
            for i, it in enumerate(items)
            if not it.is_header
            and it.fallback_labels
            and all(
                match_token(it.search_text, token)
                or ("@" not in token and any(match_token(label, token) for label in it.fallback_labels))
                for token in tokens
            )
        ]
    if not matched_items:
        return [], False

    matched_set = set(matched_items)
    visible: list[int] = []

    # Disabled choices remain searchable; only structural rows act as headers.
    i = 0
    while i < len(items):
        it = items[i]
        if it.is_header:
            header_idx = i
            group_start = i + 1
            group_end = next((j for j in range(group_start, len(items)) if items[j].is_header), len(items))
            group_matches = [j for j in range(group_start, group_end) if j in matched_set]
            if group_matches:
                visible.append(header_idx)
                visible.extend(group_matches)
            i = group_end
            continue

        if i in matched_set:
            visible.append(i)
        i += 1

    return visible, True


def coerce_pointed_at_to_selectable[T](
    items: list[SelectItem[T]],
    visible_indices: list[int],
    pointed_at: int,
) -> int:
    """Return a valid pointed_at position for selectable items.

    pointed_at is an index into visible_indices (not into items).
    """

    if not visible_indices:
        return 0

    start = pointed_at % len(visible_indices)
    for offset in range(len(visible_indices)):
        pos = (start + offset) % len(visible_indices)
        idx = visible_indices[pos]
        if items[idx].selectable:
            return pos
    for offset in range(len(visible_indices)):
        pos = (start + offset) % len(visible_indices)
        if not items[visible_indices[pos]].is_header:
            return pos
    return start


def move_pointed_at[T](items: list[SelectItem[T]], indices: list[int], pointed_at: int, delta: int) -> int:
    if not indices:
        return 0
    selectable = any(items[index].selectable for index in indices)
    for offset in range(1, len(indices) + 1):
        pos = (pointed_at + delta * offset) % len(indices)
        item = items[indices[pos]]
        if item.selectable or (not selectable and not item.is_header):
            return pos
    return pointed_at


def build_choices_tokens[T](
    items: list[SelectItem[T]],
    visible_indices: list[int],
    pointed_at: int,
    pointer: str,
    *,
    empty_message: str = "(no items)",
    highlight_pointed_item: bool = True,
    closed: Event | None = None,
    item_style_transform: ItemStyleTransform | None = None,
) -> list[tuple[str, str]]:
    """Build formatted tokens for the choice list."""
    if not visible_indices:
        return [("class:text", empty_message + "\n")]

    tokens: list[tuple[str, str]] = []
    pointer_pad = " " * (2 + len(pointer))
    pointed_prefix = f" {pointer} "
    pointed_item_index = visible_indices[pointed_at % len(visible_indices)]

    for pos, idx in enumerate(visible_indices):
        is_pointed = pos == pointed_at
        if is_pointed and not items[idx].is_header:
            tokens.append(("class:pointer" if items[idx].selectable else "class:meta", pointed_prefix))
            tokens.append(("[SetCursorPosition]", ""))
        else:
            tokens.append(("class:text", pointer_pad))

        if is_pointed and items[idx].selectable and highlight_pointed_item:
            title_tokens = _restyle_title(items[idx].title, "class:highlighted")
        else:
            title_tokens = items[idx].title

        if item_style_transform is not None:
            title_tokens = item_style_transform(title_tokens, idx, pointed_item_index)

        title_tokens = _indent_multiline_tokens(title_tokens, pointer_pad)
        tokens.extend(title_tokens)

    return tokens


def build_rounded_frame(body: Container, *, padding_x: int = 0, padding_y: int = 0) -> HSplit:
    """Build a rounded border frame around the given container."""
    border = partial(Window, style="class:frame.border", height=1)
    pad = partial(Window, style="class:frame", char=" ", always_hide_cursor=Always())

    inner: Container = body
    if padding_y > 0:
        inner = HSplit(
            [
                pad(height=padding_y, dont_extend_height=Always()),
                body,
                pad(height=padding_y, dont_extend_height=Always()),
            ],
            padding=0,
            style="class:frame",
        )

    middle_children: list[Container] = [border(width=1, char="│")]
    if padding_x > 0:
        middle_children.append(pad(width=padding_x))
    middle_children.append(inner)
    if padding_x > 0:
        middle_children.append(pad(width=padding_x))
    middle_children.append(border(width=1, char="│"))

    top = VSplit(
        [
            border(width=1, char="╭"),
            border(char="─"),
            border(width=1, char="╮"),
        ],
        height=1,
        padding=0,
    )
    middle = VSplit(middle_children, padding=0)
    bottom = VSplit(
        [
            border(width=1, char="╰"),
            border(char="─"),
            border(width=1, char="╯"),
        ],
        height=1,
        padding=0,
    )
    return HSplit([top, middle, bottom], padding=0, style="class:frame")


def _compute_split_widths(inner_width: int) -> tuple[int, int]:
    left_width = max(28, min(42, inner_width * 38 // 100))
    right_width = max(1, inner_width - left_width - _SPLIT_DIVIDER_WIDTH)
    return left_width, right_width


def _truncate_choice_lines(tokens: list[tuple[str, str]], max_width: int) -> list[tuple[str, str]]:
    """Clip each rendered line in formatted tokens to ``max_width`` cells with an ellipsis."""
    if max_width <= 0:
        return tokens

    lines: list[list[tuple[str, str]]] = [[]]
    for style, text in tokens:
        if style.startswith("[") and text == "":
            lines[-1].append((style, text))
            continue
        if "\n" not in text:
            lines[-1].append((style, text))
            continue
        parts = text.split("\n")
        for idx, part in enumerate(parts):
            if part:
                lines[-1].append((style, part))
            if idx < len(parts) - 1:
                lines.append([])

    out: list[tuple[str, str]] = []
    ellipsis_width = get_cwidth("…")
    for line_idx, line in enumerate(lines):
        total_width = sum(0 if (style.startswith("[") and text == "") else get_cwidth(text) for style, text in line)
        if total_width <= max_width:
            out.extend(line)
        else:
            budget = max(0, max_width - ellipsis_width)
            used = 0
            last_style = "class:msg"
            for style, text in line:
                if style.startswith("[") and text == "":
                    out.append((style, text))
                    continue
                last_style = style
                if used >= budget:
                    continue
                kept: list[str] = []
                for ch in text:
                    cw = get_cwidth(ch)
                    if used + cw > budget:
                        used = budget
                        break
                    kept.append(ch)
                    used += cw
                if kept:
                    out.append((style, "".join(kept)))
            if max_width >= ellipsis_width:
                out.append((last_style, "…"))
        if line_idx < len(lines) - 1:
            out.append(("", "\n"))
    return out


def _format_preview_header(
    header: list[tuple[str, str]],
    *,
    width: int,
    scroll: int,
    viewport_height: int,
    total_lines: int,
) -> list[tuple[str, str]]:
    """Build a 1-line preview header with a right-aligned scroll position when scrollable."""
    if width <= 0:
        return []
    pos_text = ""
    if total_lines > viewport_height > 0:
        start = scroll + 1
        end = min(total_lines, scroll + viewport_height)
        pos_text = f"{start}–{end} / {total_lines}"

    pos_width = get_cwidth(pos_text)
    if pos_text and width >= pos_width + 6:
        left_budget = width - pos_width - 1
        left = _truncate_choice_lines(header, left_budget)
        left_width = sum(get_cwidth(text) for _style, text in left)
        gap = max(1, width - left_width - pos_width)
        return [*left, ("class:meta", " " * gap + pos_text)]
    return _truncate_choice_lines(header, width)


def _slice_preview_lines(
    lines: list[list[tuple[str, str]]],
    *,
    scroll: int,
    viewport_height: int,
    width: int,
) -> list[tuple[str, str]]:
    """Extract the visible slice of pre-wrapped preview lines as flat prompt_toolkit fragments."""
    if not lines or viewport_height <= 0:
        return []
    visible = lines[scroll : scroll + viewport_height]
    tokens: list[tuple[str, str]] = []
    for idx, line in enumerate(visible):
        if line:
            tokens.extend(_truncate_choice_lines(line, width))
        if idx < len(visible) - 1:
            tokens.append(("", "\n"))
    return tokens


def _build_search_container(
    search_buffer: Buffer,
    search_placeholder: str,
    *,
    frame: bool = True,
    has_preview: Callable[[], bool] | None = None,
) -> tuple[Window, Container]:
    """Build the search input container with placeholder."""

    def placeholder_tokens() -> list[tuple[str, str]]:
        columns = get_app().output.get_size().columns
        preview_active = has_preview is not None and has_preview()
        if preview_active:
            if columns >= 96:
                text = (
                    f"{search_placeholder} · ↑/↓ to select · pgup/pgdn to scroll · enter/tab to confirm · esc to quit"
                )
            elif columns >= 70:
                text = f"{search_placeholder} · ↑/↓ to select · pgup/pgdn to scroll · esc to quit"
            elif columns >= 44:
                text = "↑/↓ to select · enter to confirm · esc to quit"
            elif columns >= 24:
                text = "search · esc to quit"
            else:
                text = "search"
        elif columns >= 72:
            text = f"{search_placeholder} · ↑/↓ to select · enter/tab to confirm · esc to quit"
        elif columns >= 50:
            text = f"{search_placeholder} · enter to confirm · esc to quit"
        elif columns >= 34:
            text = "enter to confirm · esc to quit"
        elif columns >= 24:
            text = "search · esc to quit"
        else:
            text = "search"
        return [("class:search_placeholder", text)]

    search_prefix_window = Window(
        FormattedTextControl([("class:search_prefix", "/ ")]),
        width=2,
        height=1,
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
    )
    input_window = Window(
        BufferControl(buffer=search_buffer),
        height=1,
        dont_extend_height=Always(),
        style="class:search_input",
    )
    placeholder_window = ConditionalContainer(
        content=Window(
            FormattedTextControl(placeholder_tokens),
            height=1,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
        ),
        filter=Condition(lambda: search_buffer.text == ""),
    )
    search_input_container = FloatContainer(
        content=input_window,
        floats=[Float(content=placeholder_window, top=0, left=0)],
    )
    search_row: Container = VSplit([search_prefix_window, search_input_container], padding=0)
    if frame:
        return input_window, build_rounded_frame(search_row)
    return input_window, search_row


# ---------------------------------------------------------------------------
# select_one: standalone single-choice selector
# ---------------------------------------------------------------------------


def select_one[T](
    *,
    message: str,
    items: list[SelectItem[T]],
    pointer: str = "→",
    style: BaseStyle | None = None,
    use_search_filter: bool = True,
    initial_value: T | None = None,
    initial_search_text: str | None = None,
    search_placeholder: str = "type to search",
    highlight_pointed_item: bool = True,
    closed: Event | None = None,
    item_style_transform: (Callable[[list[tuple[str, str]], int, int], list[tuple[str, str]]] | None) = None,
    items_provider: Callable[[], list[SelectItem[T]]] | None = None,
    preview_renderer: PreviewRenderer[T] | None = None,
) -> T | None:
    """Terminal single-choice selector based on prompt_toolkit."""
    if not items:
        return None

    # Non-interactive environments should not enter an interactive prompt.
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return None

    pointed_at = 0
    preview_scroll = 0
    initial_search = initial_search_text or ""

    search_buffer: Buffer | None = (
        Buffer(document=Document(text=initial_search, cursor_position=len(initial_search)))
        if use_search_filter
        else None
    )

    def get_filter_text() -> str:
        return search_buffer.text if (use_search_filter and search_buffer is not None) else ""

    def get_header_tokens() -> list[tuple[str, str]]:
        return [("class:question", message + " ")]

    def _modal_terminal_size() -> tuple[int, int]:
        try:
            size = get_app().output.get_size()
            return size.columns, size.rows
        except Exception:
            size = shutil.get_terminal_size((80, 24))
            return size.columns, size.lines

    def _modal_preview_mode() -> Literal["side", "bottom", "none"]:
        if preview_renderer is None:
            return "none"
        cols, rows = _modal_terminal_size()
        cap = max(1, min(max(_LIST_MIN_ROWS, rows - _LIST_RESERVED_ROWS), max(1, rows - 4)))
        if cols >= _SIDE_PREVIEW_MIN_INNER_WIDTH and cap >= 5:
            return "side"
        if cap >= _BOTTOM_PREVIEW_MIN_ROWS:
            return "bottom"
        return "none"

    def _modal_preview_width() -> int:
        cols, _ = _modal_terminal_size()
        if _modal_preview_mode() == "side":
            return _compute_split_widths(cols)[1]
        return max(1, cols)

    def _modal_current_preview() -> PreviewContent | None:
        nonlocal pointed_at, items
        if preview_renderer is None:
            return None
        if items_provider is not None:
            items = items_provider()
        indices, _ = filter_items(items, get_filter_text())
        if not indices:
            return None
        pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        item = items[indices[pointed_at % len(indices)]]
        if not item.selectable or item.value is None:
            return None
        return preview_renderer(item.value, _modal_preview_width())

    def _modal_preview_body_height() -> int:
        _, rows = _modal_terminal_size()
        cap = max(1, min(max(_LIST_MIN_ROWS, rows - _LIST_RESERVED_ROWS), max(1, rows - 4)))
        if _modal_preview_mode() == "side":
            return max(1, cap - 2)
        return max(1, cap - max(3, cap * 2 // 5) - 2)

    def get_choices_tokens() -> list[tuple[str, str]]:
        nonlocal pointed_at, items
        if items_provider is not None:
            items = items_provider()
        filter_text = get_filter_text()
        indices, matched = filter_items(items, filter_text)
        if indices:
            pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        tokens = trim_trailing_newline(
            build_choices_tokens(
                items,
                indices,
                pointed_at,
                pointer,
                empty_message="(no match)" if filter_text and not matched else "(no items)",
                highlight_pointed_item=highlight_pointed_item,
                item_style_transform=item_style_transform,
            )
        )
        mode = _modal_preview_mode()
        if mode == "side":
            left_width, _ = _compute_split_widths(_modal_terminal_size()[0])
            return _truncate_choice_lines(tokens, left_width)
        if mode == "bottom":
            return _truncate_choice_lines(tokens, max(1, _modal_terminal_size()[0]))
        return tokens

    def _step_pointer(delta: int) -> None:
        nonlocal pointed_at, preview_scroll, items
        if items_provider is not None:
            items = items_provider()
        indices, _ = filter_items(items, get_filter_text())
        if not indices:
            return

        pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        pointed_at = move_pointed_at(items, indices, pointed_at, delta)
        preview_scroll = 0

    def _step_preview_scroll(direction: int) -> None:
        nonlocal preview_scroll
        preview = _modal_current_preview()
        if preview is None:
            return
        viewport = _modal_preview_body_height()
        step = max(1, viewport // 2) * direction
        max_scroll = max(0, len(preview.lines) - viewport)
        preview_scroll = max(0, min(max_scroll, preview_scroll + step))

    def on_search_changed(_buf: Buffer) -> None:
        nonlocal pointed_at, preview_scroll
        pointed_at = 0
        preview_scroll = 0
        with contextlib.suppress(Exception):
            get_app().invalidate()

    kb = KeyBindings()

    @kb.add(Keys.ControlC, eager=True)
    def _(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    @kb.add(Keys.ControlQ, eager=True)
    def _(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    @kb.add(Keys.Down, eager=True)
    def _(event: KeyPressEvent) -> None:
        _step_pointer(+1)
        event.app.invalidate()

    @kb.add(Keys.Up, eager=True)
    def _(event: KeyPressEvent) -> None:
        _step_pointer(-1)
        event.app.invalidate()

    if preview_renderer is not None:

        @kb.add(Keys.PageUp, eager=True)
        @kb.add(Keys.ControlU, eager=True)
        def _(event: KeyPressEvent) -> None:
            _step_preview_scroll(-1)
            event.app.invalidate()

        @kb.add(Keys.PageDown, eager=True)
        @kb.add(Keys.ControlD, eager=True)
        def _(event: KeyPressEvent) -> None:
            _step_preview_scroll(+1)
            event.app.invalidate()

    @kb.add(Keys.Enter, eager=True)
    @kb.add(Keys.Tab, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal pointed_at, items
        if items_provider is not None:
            items = items_provider()
        indices, _ = filter_items(items, get_filter_text())
        if not indices:
            return

        idx = indices[pointed_at % len(indices)]
        if items[idx].is_header:
            pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
            idx = indices[pointed_at % len(indices)]
        if not items[idx].selectable:
            event.app.invalidate()
            return
        value = items[idx].value
        if value is None:
            event.app.exit(result=None)
            return
        event.app.exit(result=value)

    @kb.add(Keys.Escape, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal pointed_at, preview_scroll
        if use_search_filter and search_buffer is not None and search_buffer.text:
            search_buffer.reset(append_to_history=False)
            pointed_at = 0
            preview_scroll = 0
            event.app.invalidate()
            return
        event.app.exit(result=None)

    if use_search_filter and search_buffer is not None:
        search_buffer.on_text_changed += on_search_changed

    if initial_value is not None:
        try:
            full_index = next(i for i, it in enumerate(items) if it.value == initial_value)
            indices, _filtered = filter_items(items, get_filter_text())
            pointed_at = indices.index(full_index) if full_index in indices else 0
        except StopIteration:
            pointed_at = 0

    header_window = Window(
        FormattedTextControl(get_header_tokens),
        height=1,
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
    )
    top_spacer_window = Window(
        FormattedTextControl([("", "")]),
        height=1,
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
    )
    list_window = Window(
        FormattedTextControl(get_choices_tokens),
        width=lambda: (
            Dimension.exact(_compute_split_widths(_modal_terminal_size()[0])[0])
            if _modal_preview_mode() == "side"
            else None
        ),
        scroll_offsets=CENTERED_SCROLL_OFFSETS,
        allow_scroll_beyond_bottom=False,
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
        # Cap the list height so the picker does not consume the whole terminal
        # and push earlier output (errors, hints) off-screen. Evaluated on each
        # render so terminal resizes take effect immediately. The reserved rows
        # cover the picker's own chrome (top spacer, header, optional search
        # input) plus a small buffer for whatever the caller printed above.
        height=_list_max_height,
    )

    body_container: Container = list_window
    if preview_renderer is not None:

        def get_modal_preview_header_tokens() -> list[tuple[str, str]]:
            nonlocal preview_scroll
            preview = _modal_current_preview()
            if preview is None:
                return [("class:meta", "Preview")]
            viewport = _modal_preview_body_height()
            max_scroll = max(0, len(preview.lines) - viewport)
            preview_scroll = min(preview_scroll, max_scroll)
            return _format_preview_header(
                preview.header,
                width=_modal_preview_width(),
                scroll=preview_scroll,
                viewport_height=viewport,
                total_lines=len(preview.lines),
            )

        def get_modal_preview_body_tokens() -> list[tuple[str, str]]:
            nonlocal preview_scroll
            preview = _modal_current_preview()
            if preview is None:
                return [("class:meta", "(no preview)")]
            viewport = _modal_preview_body_height()
            max_scroll = max(0, len(preview.lines) - viewport)
            preview_scroll = min(preview_scroll, max_scroll)
            return _slice_preview_lines(
                preview.lines,
                scroll=preview_scroll,
                viewport_height=viewport,
                width=_modal_preview_width(),
            )

        modal_preview_header = Window(
            FormattedTextControl(get_modal_preview_header_tokens),
            height=1,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
            wrap_lines=False,
        )
        modal_preview_divider = Window(height=1, char="─", style="class:lines", always_hide_cursor=Always())
        modal_preview_body = Window(
            FormattedTextControl(get_modal_preview_body_tokens),
            height=_modal_preview_body_height,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
            wrap_lines=False,
        )
        modal_v_divider = VSplit(
            [
                Window(width=1, char=" ", always_hide_cursor=Always()),
                Window(width=1, char="│", style="class:lines", always_hide_cursor=Always()),
                Window(width=1, char=" ", always_hide_cursor=Always()),
            ],
            padding=0,
        )
        modal_h_divider = Window(height=1, char="─", style="class:lines", always_hide_cursor=Always())
        modal_side_container = VSplit(
            [list_window, modal_v_divider, HSplit([modal_preview_header, modal_preview_divider, modal_preview_body])],
            padding=0,
        )
        modal_bottom_container = HSplit(
            [list_window, modal_h_divider, modal_preview_header, modal_preview_body],
            padding=0,
        )
        body_container = DynamicContainer(
            lambda: (
                modal_side_container
                if _modal_preview_mode() == "side"
                else modal_bottom_container
                if _modal_preview_mode() == "bottom"
                else list_window
            )
        )

    search_container: Container | None = None
    search_input_window: Window | None = None
    if use_search_filter and search_buffer is not None:
        search_input_window, search_container = _build_search_container(
            search_buffer,
            search_placeholder,
            frame=False,
            has_preview=(lambda: _modal_preview_mode() != "none") if preview_renderer is not None else None,
        )

    base_style = get_base_style()
    merged_style = merge_styles([base_style, style] if style is not None else [base_style])

    root_children: list[Container] = [top_spacer_window, header_window]
    if search_container is not None:
        root_children.append(search_container)
    root_children.append(body_container)

    app: Application[T | None] = create_modal_application(
        lambda: Application(
            layout=Layout(HSplit(root_children), focused_element=search_input_window or list_window),
            key_bindings=merge_key_bindings([load_key_bindings(), kb]),
            style=merged_style,
            mouse_support=False,
            full_screen=False,
            erase_when_done=True,
            refresh_interval=1.0 if items_provider is not None else None,
            # Force 24-bit color so hex styles render exactly as specified
            # instead of being snapped to the xterm-256 palette.
            color_depth=ColorDepth.TRUE_COLOR,
        )
    )
    app.renderer.cpr_not_supported_callback = lambda: None
    return run_modal(app, closed)


# ---------------------------------------------------------------------------
# SelectOverlay: embedded overlay for existing prompt_toolkit Application
# ---------------------------------------------------------------------------

# Fallback for the host application's rows around an embedded overlay (prompt
# line, rules, footer) when no ``get_reserved_rows`` callback is provided.
_OVERLAY_FALLBACK_HOST_ROWS = 3


def overlay_list_cap(*, configured_height: int, terminal_rows: int, overhead_rows: int) -> int:
    """Rows an embedded overlay list may use on the current terminal.

    Shrinks with the terminal height and floors at one row so short terminals
    show fewer items instead of overflowing the enclosing HSplit, which
    prompt_toolkit renders as "Window too small...".
    """
    if terminal_rows <= 0:
        return max(1, configured_height)
    return max(1, min(configured_height, terminal_rows - overhead_rows))


class SelectOverlay[T]:
    """Embedded single-choice selector overlay for an existing prompt_toolkit Application.

    Unlike `select_one()`, this does not create or run a new Application.
    It is designed for use inside an already-running PromptSession.app.
    """

    def __init__(
        self,
        *,
        pointer: str = "→",
        use_search_filter: bool = True,
        search_placeholder: str = "type to search",
        list_height: int = 8,
        highlight_pointed_item: bool = True,
        item_style_transform: ItemStyleTransform | None = None,
        match_search_token: Callable[[str, str], bool] = matches_search_token,
        escape_clears_search: bool = True,
        closed: Event | None = None,
        on_select: Callable[[T], Coroutine[Any, Any, None] | None] | None = None,
        on_cancel: Callable[[], Coroutine[Any, Any, None] | None] | None = None,
        get_reserved_rows: Callable[[], int] | None = None,
        preview_renderer: PreviewRenderer[T] | None = None,
    ) -> None:
        self._pointer = pointer
        self._use_search_filter = use_search_filter
        self._search_placeholder = search_placeholder
        self._list_height = max(1, list_height)
        # Host callback reporting how many rows the surrounding layout keeps
        # for itself while the overlay is open, so the list can shrink to fit.
        self._get_reserved_rows = get_reserved_rows
        self._highlight_pointed_item = highlight_pointed_item
        self._item_style_transform = item_style_transform
        self._match_search_token = match_search_token
        self._escape_clears_search = escape_clears_search
        self._on_select = on_select
        self._on_cancel = on_cancel
        self._preview_renderer = preview_renderer

        self._is_open = False
        self.text_entry = False
        self._message: str = ""
        self._items: list[SelectItem[T]] = []
        self._pointed_at = 0
        self._preview_scroll = 0

        self._prev_focus: Window | None = None
        self._search_buffer = Buffer(on_text_changed=self._on_search_changed)

        self._list_window: Window | None = None
        self._preview_body_window: Window | None = None
        self._search_input_window: Window | None = None

        self.key_bindings = self._build_key_bindings()
        self.container = self._build_layout()

    def _get_filter_text(self) -> str:
        return self._search_buffer.text if self._use_search_filter else ""

    def _get_visible_indices(self) -> tuple[list[int], bool]:
        if self.text_entry:
            return list(range(len(self._items))), True
        return filter_items(self._items, self._get_filter_text(), self._match_search_token)

    def _terminal_size(self) -> tuple[int, int]:
        try:
            size = get_app().output.get_size()
            return size.columns, size.rows
        except Exception:
            return 80, 0

    def _body_cap(self) -> int:
        # Dynamic height: min of configured height and available terminal
        # space. The overlay's own chrome is the frame borders (2), the
        # header row, and the optional search row; the host's rows come
        # from ``get_reserved_rows`` (fallback: a rough prompt-area guess).
        chrome_rows = 3 + (1 if self._use_search_filter else 0)
        host_rows = _OVERLAY_FALLBACK_HOST_ROWS
        if self._get_reserved_rows is not None:
            with contextlib.suppress(Exception):
                host_rows = max(0, int(self._get_reserved_rows()))
        _, terminal_rows = self._terminal_size()
        if terminal_rows <= 0:
            return self._list_height
        return overlay_list_cap(
            configured_height=self._list_height,
            terminal_rows=terminal_rows,
            overhead_rows=chrome_rows + host_rows,
        )

    def _preview_layout_mode(self) -> Literal["side", "bottom", "none"]:
        if self._preview_renderer is None:
            return "none"
        columns, _ = self._terminal_size()
        inner_width = max(1, columns - 4)
        cap = self._body_cap()
        if inner_width >= _SIDE_PREVIEW_MIN_INNER_WIDTH and cap >= 5:
            return "side"
        if cap >= _BOTTOM_PREVIEW_MIN_ROWS:
            return "bottom"
        return "none"

    def _preview_width(self) -> int:
        columns, _ = self._terminal_size()
        inner_width = max(1, columns - 4)
        if self._preview_layout_mode() == "side":
            return _compute_split_widths(inner_width)[1]
        return inner_width

    def _current_preview(self) -> PreviewContent | None:
        if self._preview_renderer is None:
            return None
        indices, _ = self._get_visible_indices()
        if not indices:
            return None
        self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
        item = self._items[indices[self._pointed_at % len(indices)]]
        if not item.selectable or item.value is None:
            return None
        return self._preview_renderer(item.value, self._preview_width())

    def _visible_list_lines(self, cap: int) -> int:
        indices, _ = self._get_visible_indices()
        if not indices:
            return 1
        visible_lines = 0
        for idx in indices:
            item = self._items[idx]
            newlines = sum(text.count("\n") for _style, text in item.title)
            visible_lines += max(1, newlines)
            if visible_lines >= cap:
                break
        return max(1, min(cap, visible_lines))

    def _list_pane_height(self) -> int:
        cap = self._body_cap()
        mode = self._preview_layout_mode()
        if mode == "none":
            return self._visible_list_lines(cap)
        if mode == "side":
            list_lines = self._visible_list_lines(cap)
            return min(cap, max(list_lines, min(cap, 14)))
        list_cap = max(3, cap * 2 // 5)
        return self._visible_list_lines(list_cap)

    def _preview_body_height(self) -> int:
        mode = self._preview_layout_mode()
        if mode == "side":
            return max(1, self._list_pane_height() - 2)
        if mode == "bottom":
            cap = self._body_cap()
            list_h = self._list_pane_height()
            body_cap = max(1, cap - list_h - 2)
            return min(body_cap, 10)
        return 1

    def _scroll_preview(self, direction: int) -> None:
        preview = self._current_preview()
        if preview is None:
            return
        viewport = self._preview_body_height()
        step = max(1, viewport // 2) * direction
        max_scroll = max(0, len(preview.lines) - viewport)
        self._preview_scroll = max(0, min(max_scroll, self._preview_scroll + step))

    @property
    def input_text(self) -> str:
        return self._get_filter_text()

    def _on_search_changed(self, _buf: Buffer) -> None:
        self._pointed_at = 0
        self._preview_scroll = 0
        with contextlib.suppress(Exception):
            get_app().invalidate()

    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        is_open_filter = Condition(lambda: self._is_open)
        preview_active_filter = Condition(lambda: self._is_open and self._preview_renderer is not None)

        def _step_pointer(delta: int) -> None:
            indices, _ = self._get_visible_indices()
            if not indices:
                return

            self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
            self._pointed_at = move_pointed_at(self._items, indices, self._pointed_at, delta)
            self._preview_scroll = 0

        @kb.add(Keys.Down, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            _step_pointer(+1)
            event.app.invalidate()

        @kb.add(Keys.Up, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            _step_pointer(-1)
            event.app.invalidate()

        @kb.add(Keys.PageUp, filter=preview_active_filter, eager=True)
        @kb.add(Keys.ControlU, filter=preview_active_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            self._scroll_preview(-1)
            event.app.invalidate()

        @kb.add(Keys.PageDown, filter=preview_active_filter, eager=True)
        @kb.add(Keys.ControlD, filter=preview_active_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            self._scroll_preview(+1)
            event.app.invalidate()

        @kb.add(Keys.Enter, filter=is_open_filter, eager=True)
        @kb.add(Keys.Tab, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            indices, _ = self._get_visible_indices()
            if not indices:
                return

            self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
            idx = indices[self._pointed_at % len(indices)]
            if not self._items[idx].selectable:
                return
            value = self._items[idx].value
            if value is None:
                self._close_and_invoke_cancel(event)
                return
            self.close()

            if self._on_select is None:
                return

            result = self._on_select(value)
            if hasattr(result, "__await__"):
                event.app.create_background_task(result)

        @kb.add(Keys.Escape, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._escape_clears_search and self._get_filter_text():
                self._search_buffer.reset(append_to_history=False)
                self._pointed_at = 0
                self._preview_scroll = 0
                event.app.invalidate()
                return
            self._close_and_invoke_cancel(event)

        @kb.add(Keys.Backspace, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._get_filter_text():
                self._search_buffer.delete_before_cursor()
                event.app.invalidate()
                return
            self._close_and_invoke_cancel(event)

        @kb.add(Keys.ControlL, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            self._close_and_invoke_cancel(event)
            event.app.invalidate()

        @kb.add(Keys.ControlC, filter=is_open_filter, eager=True)
        def _(event: KeyPressEvent) -> None:
            self._close_and_invoke_cancel(event)

        return kb

    def _close_and_invoke_cancel(self, event: KeyPressEvent) -> None:
        self.close()
        if self._on_cancel is not None:
            result = self._on_cancel()
            if hasattr(result, "__await__"):
                event.app.create_background_task(result)

    def _build_layout(self) -> ConditionalContainer:
        def get_header_tokens() -> list[tuple[str, str]]:
            return [("class:question", self._message + " ")]

        def get_choices_tokens() -> list[tuple[str, str]]:
            filter_text = self._get_filter_text()
            indices, matched = self._get_visible_indices()
            if indices:
                self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
            tokens = trim_trailing_newline(
                build_choices_tokens(
                    self._items,
                    indices,
                    self._pointed_at,
                    self._pointer,
                    empty_message="(no match)" if filter_text and not matched else "(no items)",
                    highlight_pointed_item=self._highlight_pointed_item,
                    item_style_transform=self._item_style_transform,
                )
            )
            mode = self._preview_layout_mode()
            if mode == "side":
                columns, _ = self._terminal_size()
                left_width, _ = _compute_split_widths(max(1, columns - 4))
                return _truncate_choice_lines(tokens, left_width)
            if mode == "bottom":
                columns, _ = self._terminal_size()
                return _truncate_choice_lines(tokens, max(1, columns - 4))
            return tokens

        def get_list_width() -> Dimension | None:
            if self._preview_layout_mode() != "side":
                return None
            columns, _ = self._terminal_size()
            left_width, _ = _compute_split_widths(max(1, columns - 4))
            return Dimension.exact(left_width)

        def get_preview_header_tokens() -> list[tuple[str, str]]:
            preview = self._current_preview()
            if preview is None:
                return [("class:meta", "Preview")]
            viewport = self._preview_body_height()
            max_scroll = max(0, len(preview.lines) - viewport)
            self._preview_scroll = min(self._preview_scroll, max_scroll)
            return _format_preview_header(
                preview.header,
                width=self._preview_width(),
                scroll=self._preview_scroll,
                viewport_height=viewport,
                total_lines=len(preview.lines),
            )

        def get_preview_body_tokens() -> list[tuple[str, str]]:
            preview = self._current_preview()
            if preview is None:
                return [("class:meta", "(no preview)")]
            viewport = self._preview_body_height()
            max_scroll = max(0, len(preview.lines) - viewport)
            self._preview_scroll = min(self._preview_scroll, max_scroll)
            return _slice_preview_lines(
                preview.lines,
                scroll=self._preview_scroll,
                viewport_height=viewport,
                width=self._preview_width(),
            )

        header_window = Window(
            FormattedTextControl(get_header_tokens),
            height=1,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
        )

        list_window = Window(
            FormattedTextControl(get_choices_tokens, focusable=True, modal=True),
            width=get_list_width,
            height=self._list_pane_height,
            scroll_offsets=CENTERED_SCROLL_OFFSETS,
            allow_scroll_beyond_bottom=False,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
        )
        self._list_window = list_window

        preview_header_window = Window(
            FormattedTextControl(get_preview_header_tokens),
            height=1,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
            wrap_lines=False,
        )
        preview_divider_window = Window(height=1, char="─", style="class:lines", always_hide_cursor=Always())
        preview_body_window = Window(
            FormattedTextControl(get_preview_body_tokens),
            height=self._preview_body_height,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
            wrap_lines=False,
        )
        self._preview_body_window = preview_body_window

        v_divider = VSplit(
            [
                Window(width=1, char=" ", always_hide_cursor=Always()),
                Window(width=1, char="│", style="class:lines", always_hide_cursor=Always()),
                Window(width=1, char=" ", always_hide_cursor=Always()),
            ],
            padding=0,
        )
        h_divider = Window(height=1, char="─", style="class:lines", always_hide_cursor=Always())
        side_body = VSplit(
            [list_window, v_divider, HSplit([preview_header_window, preview_divider_window, preview_body_window])],
            padding=0,
        )
        bottom_body = HSplit(
            [list_window, h_divider, preview_header_window, preview_body_window],
            padding=0,
        )
        body_container = DynamicContainer(
            lambda: (
                side_body
                if self._preview_layout_mode() == "side"
                else bottom_body
                if self._preview_layout_mode() == "bottom"
                else list_window
            )
        )

        self._search_input_window, search_container = _build_search_container(
            self._search_buffer,
            self._search_placeholder,
            frame=False,
            has_preview=lambda: self._preview_layout_mode() != "none",
        )
        root_children: list[Container] = [
            header_window,
            ConditionalContainer(search_container, filter=Condition(lambda: self._use_search_filter)),
            body_container,
        ]

        framed_content = build_rounded_frame(HSplit(root_children, padding=0), padding_x=1)
        return ConditionalContainer(content=framed_content, filter=Condition(lambda: self._is_open))

    @property
    def is_open(self) -> bool:
        return self._is_open

    def configure(
        self,
        *,
        pointer: str = "→",
        use_search_filter: bool = True,
        highlight_pointed_item: bool = True,
        item_style_transform: ItemStyleTransform | None = None,
        preview_renderer: PreviewRenderer[T] | None = None,
    ) -> None:
        self._pointer = pointer
        self._use_search_filter = use_search_filter
        self._highlight_pointed_item = highlight_pointed_item
        self._item_style_transform = item_style_transform
        self._preview_renderer = preview_renderer
        self._preview_scroll = 0

    def set_content(self, *, message: str, items: list[SelectItem[T]], initial_value: T | None = None) -> None:
        self._message = message
        self._items = items

        self._search_buffer.reset(append_to_history=False)
        self._pointed_at = 0
        self._preview_scroll = 0
        if initial_value is not None:
            try:
                full_index = next(i for i, it in enumerate(items) if it.value == initial_value)
                self._pointed_at = full_index
            except StopIteration:
                self._pointed_at = 0

    def _min_required_rows(self) -> int:
        chrome_rows = 3 + (1 if self._use_search_filter else 0)
        min_host_rows = 1 if self._get_reserved_rows is not None else 0
        return chrome_rows + 1 + min_host_rows

    def open(self) -> bool:
        if self._is_open:
            return True
        app = get_app()
        with contextlib.suppress(Exception):
            terminal_rows = app.output.get_size().rows
            if 0 < terminal_rows < self._min_required_rows():
                return False
        self._is_open = True
        self._prev_focus = cast(Window | None, getattr(app.layout, "current_window", None))
        with contextlib.suppress(Exception):
            if self._use_search_filter and self._search_input_window is not None:
                app.layout.focus(self._search_input_window)
            elif self._list_window is not None:
                app.layout.focus(self._list_window)
        app.invalidate()
        return True

    def close(self) -> None:
        if not self._is_open:
            return
        self._is_open = False
        app = get_app()
        prev = self._prev_focus
        self._prev_focus = None
        if prev is not None:
            with contextlib.suppress(Exception):
                app.layout.focus(prev)
        app.invalidate()
