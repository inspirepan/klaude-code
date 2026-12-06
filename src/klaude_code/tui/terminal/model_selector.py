"""Unified interactive model selector with effort slider and speed toggle.

Used by both the embedded Ctrl+L overlay and the standalone /model / CLI modal
so both entry points share identical layout, key bindings, and save semantics:
- ↑/↓: navigate models (each row remembers its own effort)
- ←/→: adjust reasoning effort on the slider
- tab: cycle speed tier (standard / fast / ultra) when the model supports speeds
- enter: select for current session and remember explicit effort edits
- ctrl-s: select and save as default
- esc: clear search filter or close
"""

from __future__ import annotations

import contextlib
import shutil
import sys
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from threading import Event
from typing import Any, cast

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Always, Condition
from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from prompt_toolkit.key_binding.defaults import load_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, Float, FloatContainer, HSplit, Layout, VSplit, Window
from prompt_toolkit.layout.containers import Container
from prompt_toolkit.layout.controls import BufferControl, FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.styles import merge_styles
from prompt_toolkit.styles.base import BaseStyle

from klaude_code.protocol.llm_param import EffortLevel, clamp_effort, format_model_selector, is_valid_effort
from klaude_code.protocol.model_catalog import ModelCatalogEntry
from klaude_code.tui.input.pt_theme import get_base_style
from klaude_code.tui.terminal.modal import create_modal_application, run_modal
from klaude_code.tui.terminal.selector import (
    CENTERED_SCROLL_OFFSETS,
    SelectItem,
    build_choices_tokens,
    build_rounded_frame,
    coerce_pointed_at_to_selectable,
    filter_items,
    matches_search_token,
    move_pointed_at,
    overlay_list_cap,
    trim_trailing_newline,
)

_SLIDER_SLOT_WIDTH = 9
_MODAL_LIST_MIN_ROWS = 6
_MODAL_EXTRA_BUFFER_ROWS = 4
_OVERLAY_FALLBACK_HOST_ROWS = 3


@dataclass(frozen=True, slots=True)
class ModelSelectionResult:
    """Confirmed choice from the Switch Model picker."""

    selector: str
    save_as_default: bool = False
    model_efforts: dict[str, EffortLevel] | None = None


@dataclass(frozen=True, slots=True)
class ModelOptionInfo:
    """Capability metadata for one selectable model row."""

    selector: str
    model_name: str
    provider: str
    supported_efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    supported_speeds: tuple[str, ...] = ()


def _format_picker_meta_parts(
    model: ModelCatalogEntry,
    display_name: str,
    *,
    effort_override: str | None = None,
    speed_override: str | None = None,
) -> list[tuple[str, str]]:
    """Format concise picker row metadata: ``<effort>`` + ``<speed>`` (omitting noise).

    Drops verbose protocol fields (``summary``, ``verbosity``, ``adaptive thinking``,
    ``provider routing``, redundant ``reasoning``/``effort`` prefixes) and never
    shows ``fast`` unless a speed tier is actually active.
    """
    parts: list[tuple[str, str]] = []
    raw_params = model.params
    effort = effort_override if effort_override is not None else model.default_effort

    # Keep reasoning mode visible unless the name already says Pro.
    pro_label = next((p.removeprefix("reasoning ") for p in raw_params if p.startswith("reasoning pro")), None)
    effort_label = pro_label if pro_label and not display_name.casefold().endswith(" pro") else effort
    if effort_label:
        parts.append(("class:meta", effort_label))

    if speed_override:
        parts.append(("class:accent.yellow", speed_override))

    for param in raw_params:
        if param.startswith("thinking budget ") or param == "no vision":
            parts.append(("class:meta", param))

    return parts


def build_model_select_items(
    models: Sequence[ModelCatalogEntry],
    *,
    highlighted_selectors: set[str] | None = None,
    current_selector: str | None = None,
    effort_for_selector: Callable[[str], str | None] | None = None,
    speed_for_selector: Callable[[str], str | None] | None = None,
) -> list[SelectItem[str]]:
    """Build SelectItem list from model catalog entries."""
    highlighted = highlighted_selectors or set()

    # Group models by provider in stable insertion order.
    provider_grouped: dict[str, list[ModelCatalogEntry]] = {}
    for m in models:
        provider_grouped.setdefault(m.provider, []).append(m)

    items: list[SelectItem[str]] = []
    for group_name, group_models in provider_grouped.items():
        provider_label = group_models[0].provider_label
        items.append(
            SelectItem(
                title=[("class:meta class:accent.yellow", (provider_label or group_name) + "\n")],
                value=None,
                search_text=group_name,
                selectable=False,
            )
        )

        for m in group_models:
            display_name = m.model_label or m.model_name
            effort_override = effort_for_selector(m.selector) if effort_for_selector is not None else None
            speed_override = speed_for_selector(m.selector) if speed_for_selector is not None else None
            meta_tokens = _format_picker_meta_parts(
                m,
                display_name,
                effort_override=effort_override,
                speed_override=speed_override,
            )
            if m.selector == current_selector:
                meta_tokens.append(("class:meta", "(current)"))

            title: list[tuple[str, str]] = [("class:msg", display_name)]
            for meta_token in meta_tokens:
                title.extend([("class:meta", " · "), meta_token])
            title.append(("class:meta", "\n"))

            if m.selector in highlighted:
                title = [("class:picker.suggested class:picker.suggested.badge", "★ ")] + [
                    (f"{style} class:picker.suggested", text) for style, text in title
                ]
            else:
                title.insert(0, ("class:msg", "  "))

            model_id_str = m.model_id or "N/A"
            aliases = " ".join(m.model_alias)
            search_text = f"{m.selector} {m.model_name} {aliases} {model_id_str} {group_name}"
            fallback_labels = tuple(label for label in (m.model_label, provider_label) if label)
            items.append(
                SelectItem(
                    title=title,
                    value=m.selector,
                    search_text=search_text,
                    exact_label=m.model_label,
                    fallback_labels=fallback_labels,
                )
            )

    return items


def build_model_option_infos(models: Sequence[ModelCatalogEntry]) -> dict[str, ModelOptionInfo]:
    """Extract capability info keyed by base selector from ModelCatalogEntry objects."""
    return {
        model.selector: ModelOptionInfo(
            selector=model.selector,
            model_name=model.model_name,
            provider=model.provider,
            supported_efforts=tuple(model.supported_efforts),
            default_effort=model.default_effort,
            supported_speeds=tuple(model.supported_speeds),
        )
        for model in models
        if model.selector
    }


class ModelPickerState:
    """Keep effort per model and share speed across models."""

    def __init__(
        self,
        options_by_selector: dict[str, ModelOptionInfo],
        *,
        initial_efforts: Mapping[str, str] | None = None,
        query_efforts: Mapping[str, str] | None = None,
        initial_speed: str | None = None,
        model_efforts: Mapping[str, EffortLevel] | None = None,
    ) -> None:
        self._options = options_by_selector
        self._initial_efforts = dict(initial_efforts or {})
        self._query_efforts = dict(query_efforts or {})
        self._model_efforts = dict(model_efforts or {})
        self._edited_efforts: dict[str, EffortLevel] = {}
        self.desired_speed: str | None = initial_speed
        self.has_any_effort_slider: bool = any(len(o.supported_efforts) > 1 for o in options_by_selector.values())
        self.has_any_effort: bool = any(
            bool(o.supported_efforts) or o.default_effort is not None for o in options_by_selector.values()
        )
        self.has_any_speed: bool = any(bool(o.supported_speeds) for o in options_by_selector.values())

    def info_for(self, selector: str | None) -> ModelOptionInfo | None:
        if selector is None:
            return None
        return self._options.get(selector)

    def active_effort(self, selector: str | None) -> str | None:
        info = self.info_for(selector)
        if info is None:
            return None
        if not info.supported_efforts:
            return info.default_effort
        edited = self._edited_efforts.get(info.selector)
        if edited is not None:
            return edited
        initial = self._query_efforts.get(info.selector) or self._initial_efforts.get(info.selector)
        if initial is not None:
            clamped = clamp_effort(info.supported_efforts, initial)
            if clamped is not None:
                return clamped
        saved = self._model_efforts.get(info.selector)
        if saved in info.supported_efforts:
            return saved
        if info.default_effort and info.default_effort in info.supported_efforts:
            return info.default_effort
        return info.supported_efforts[0]

    def active_speed(self, selector: str | None) -> str | None:
        info = self.info_for(selector)
        if info is None or not info.supported_speeds:
            return None
        if self.desired_speed in info.supported_speeds:
            return self.desired_speed
        return None

    def step_effort(self, selector: str | None, delta: int) -> bool:
        info = self.info_for(selector)
        if info is None or len(info.supported_efforts) <= 1:
            return False
        current = self.active_effort(selector)
        try:
            idx = info.supported_efforts.index(current) if current is not None else 0
        except ValueError:
            idx = 0
        next_idx = max(0, min(len(info.supported_efforts) - 1, idx + delta))
        if next_idx == idx:
            return False
        effort = info.supported_efforts[next_idx]
        if not is_valid_effort(effort):
            return False
        self._edited_efforts[info.selector] = effort
        return True

    def cycle_speed(self, selector: str | None) -> bool:
        info = self.info_for(selector)
        if info is None or not info.supported_speeds:
            return False
        choices: list[str | None] = [None, *info.supported_speeds]
        current = self.active_speed(selector)
        try:
            idx = choices.index(current)
        except ValueError:
            idx = 0
        self.desired_speed = choices[(idx + 1) % len(choices)]
        return True

    def resolve_selector(self, selector: str) -> str:
        info = self.info_for(selector)
        if info is None:
            return selector
        return format_model_selector(
            info.model_name,
            provider=info.provider or None,
            effort=self.active_effort(selector),
            default_effort=info.default_effort,
            speed=self.active_speed(selector),
        )

    def selection(self, selector: str, *, save_as_default: bool, remember_efforts: bool = True) -> ModelSelectionResult:
        model_efforts = None
        if remember_efforts:
            model_efforts = self._edited_efforts.copy()
            if save_as_default or selector in self._query_efforts:
                info = self.info_for(selector)
                effort = self.active_effort(selector)
                if (
                    info is not None
                    and len(info.supported_efforts) > 1
                    and effort is not None
                    and is_valid_effort(effort)
                ):
                    model_efforts[selector] = effort
        return ModelSelectionResult(
            selector=self.resolve_selector(selector),
            save_as_default=save_as_default,
            model_efforts=model_efforts or None,
        )


def build_effort_bar_tokens(
    info: ModelOptionInfo | None,
    active_effort: str | None,
) -> StyleAndTextTuples:
    """Render the horizontal Effort slider bar modeled after Switch Model UI."""
    if info is None:
        return []

    levels = info.supported_efforts
    if len(levels) <= 1:
        label = active_effort or info.default_effort or "default"
        return [
            ("class:meta", "  Effort   "),
            ("class:meta", f"{label} (fixed)"),
        ]

    try:
        active_idx = levels.index(active_effort) if active_effort is not None else 0
    except ValueError:
        active_idx = 0

    slot_w = _SLIDER_SLOT_WIDTH
    center = slot_w // 2
    left_arrow_style = "class:accent.blue" if active_idx > 0 else "class:lines"
    right_arrow_style = "class:accent.blue" if active_idx < len(levels) - 1 else "class:lines"

    # Line 1: Effort   ◂   ●━━━━━━◎──────○   ▸
    tokens: StyleAndTextTuples = [
        ("class:meta", "  Effort   "),
        (left_arrow_style, "◂"),
        ("class:meta", "  "),
        ("class:meta", " " * center),
    ]
    for i in range(len(levels)):
        if i < active_idx:
            tokens.append(("class:accent.yellow", "●"))
        elif i == active_idx:
            tokens.append(("class:accent.yellow bold", "◎"))
        else:
            tokens.append(("class:lines", "○"))
        if i < len(levels) - 1:
            connector_len = slot_w - 1
            if i < active_idx:
                tokens.append(("class:accent.yellow", "━" * connector_len))
            else:
                tokens.append(("class:lines", "─" * connector_len))
    trailing_pad = slot_w - center - 1
    tokens.extend(
        [
            ("class:meta", " " * trailing_pad),
            ("class:meta", "  "),
            (right_arrow_style, "▸"),
            ("", "\n"),
        ]
    )

    # Line 2: aligned level names under each node
    tokens.append(("class:meta", "              "))
    for i, level in enumerate(levels):
        centered = f"{level:^{slot_w}}"
        style = "class:accent.yellow bold" if i == active_idx else "class:meta"
        tokens.append((style, centered))
    return tokens


def build_speed_bar_tokens(
    info: ModelOptionInfo | None,
    active_speed: str | None,
) -> StyleAndTextTuples:
    """Render the Speed tier row when the pointed model defines named speeds."""
    if info is None or not info.supported_speeds:
        return []
    choices: list[tuple[str | None, str]] = [(None, "standard"), *((s, s) for s in info.supported_speeds)]
    tokens: StyleAndTextTuples = [("class:meta", "  Speed    ")]
    for idx, (speed_val, label) in enumerate(choices):
        if idx > 0:
            tokens.append(("class:lines", " · "))
        if speed_val == active_speed:
            tokens.append(("class:accent.yellow bold", label))
        else:
            tokens.append(("class:meta", label))
    tokens.append(("class:lines", "   (tab to switch)"))
    return tokens


def build_model_picker_hints(
    info: ModelOptionInfo | None,
    *,
    allow_save_default: bool,
    columns: int = 80,
) -> StyleAndTextTuples:
    """Render explicit keyboard hints so every shortcut is discoverable."""
    pairs: list[tuple[str, str]] = [("↑/↓", "Navigate")]
    if info is not None and len(info.supported_efforts) > 1:
        pairs.append(("←/→", "Effort"))
    if info is not None and info.supported_speeds:
        pairs.append(("tab", "Speed"))
    pairs.append(("enter", "Select"))
    if allow_save_default:
        pairs.append(("ctrl-s", "Save default"))
    pairs.append(("esc", "Cancel"))

    prefix = "  Keyboard: "
    cont_prefix = "            "
    max_width = max(40, columns - 4)

    tokens: StyleAndTextTuples = [("class:meta bold", prefix)]
    line_len = len(prefix)
    for idx, (key_label, desc) in enumerate(pairs):
        entry_text = f"{key_label} {desc}"
        sep = "  " if idx > 0 and line_len > len(cont_prefix) else ""
        if idx > 0 and line_len + len(sep) + len(entry_text) > max_width:
            tokens.append(("", "\n"))
            tokens.append(("class:meta", cont_prefix))
            line_len = len(cont_prefix)
            sep = ""
        if sep:
            tokens.append(("class:meta", sep))
            line_len += len(sep)
        tokens.append(("class:accent.blue", key_label))
        tokens.append(("class:meta", f" {desc}"))
        line_len += len(entry_text)
    return tokens


def _build_compact_search_container(
    search_buffer: Buffer,
    search_placeholder: str = "type to filter models",
) -> tuple[Window, Container]:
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
            FormattedTextControl([("class:search_placeholder", search_placeholder)]),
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
    return input_window, VSplit([search_prefix_window, search_input_container], padding=0)


def _footer_row_count(tokens: StyleAndTextTuples) -> int:
    if not tokens:
        return 0
    return 1 + sum(item[1].count("\n") for item in tokens)


def _stable_hint_tokens(
    state: ModelPickerState,
    info: ModelOptionInfo | None,
    *,
    allow_save_default: bool,
    columns: int,
) -> StyleAndTextTuples:
    """Pad keyboard hints to the picker's widest row count so wrapping never shifts layout."""
    hint_tokens = build_model_picker_hints(info, allow_save_default=allow_save_default, columns=columns)
    max_cap_info = ModelOptionInfo(
        selector="",
        model_name="",
        provider="",
        supported_efforts=("low", "high") if state.has_any_effort_slider else (),
        supported_speeds=("fast",) if state.has_any_speed else (),
    )
    max_hint_rows = _footer_row_count(
        build_model_picker_hints(max_cap_info, allow_save_default=allow_save_default, columns=columns)
    )
    hint_rows = _footer_row_count(hint_tokens)
    if hint_rows < max_hint_rows:
        hint_tokens = [*hint_tokens, *([("", "\n")] * (max_hint_rows - hint_rows))]
    return hint_tokens


def _build_footer_tokens(
    state: ModelPickerState,
    pointed_selector: str | None,
    *,
    allow_save_default: bool,
    columns: int,
) -> StyleAndTextTuples:
    """Build footer tokens with a constant row height across all models in ``state``.

    Keeping the footer height invariant prevents the selector frame and list
    viewport from jumping up/down (and forcing full-overlay repaints) when
    navigating between models with different effort/speed capabilities.
    """
    info = state.info_for(pointed_selector)
    effort_tokens = build_effort_bar_tokens(info, state.active_effort(pointed_selector))
    speed_tokens = build_speed_bar_tokens(info, state.active_speed(pointed_selector))
    hint_tokens = _stable_hint_tokens(state, info, allow_save_default=allow_save_default, columns=columns)

    target_effort_rows = 2 if state.has_any_effort_slider else (1 if state.has_any_effort else 0)
    tokens: StyleAndTextTuples = []
    if target_effort_rows > 0:
        tokens.append(("", "\n"))
        if effort_tokens:
            tokens.extend(effort_tokens)
            effort_rows = _footer_row_count(effort_tokens)
        else:
            effort_rows = 1
        if effort_rows < target_effort_rows:
            tokens.extend([("", "\n")] * (target_effort_rows - effort_rows))

    if state.has_any_speed:
        tokens.append(("", "\n"))
        if speed_tokens:
            tokens.extend(speed_tokens)
        elif info is not None:
            tokens.extend([("class:meta", "  Speed    "), ("class:lines", "standard (fixed)")])

    tokens.append(("", "\n"))
    tokens.extend(hint_tokens)
    return tokens


# ---------------------------------------------------------------------------
# ModelSelectOverlay: embedded overlay for PromptToolkitInput (Ctrl+L)
# ---------------------------------------------------------------------------


class ModelSelectOverlay:
    """Embedded Switch Model picker with effort slider and speed toggle."""

    def __init__(
        self,
        *,
        pointer: str = "→",
        list_height: int = 16,
        allow_save_default: bool = True,
        on_select: Callable[[ModelSelectionResult], Coroutine[Any, Any, None] | None] | None = None,
        on_cancel: Callable[[], Coroutine[Any, Any, None] | None] | None = None,
        get_reserved_rows: Callable[[], int] | None = None,
    ) -> None:
        self._pointer = pointer
        self._list_height = max(1, list_height)
        self._allow_save_default = allow_save_default
        self._on_select = on_select
        self._on_cancel = on_cancel
        self._get_reserved_rows = get_reserved_rows

        self._is_open = False
        self._message = "Switch Model"
        self._models: list[Any] = []
        self._current_selector: str | None = None
        self._items: list[SelectItem[str]] = []
        self._pointed_at = 0
        self._state = ModelPickerState({})

        self._prev_focus: Window | None = None
        self._search_buffer = Buffer(on_text_changed=self._on_search_changed)
        self._list_window: Window | None = None
        self._search_input_window: Window | None = None

        self.key_bindings = self._build_key_bindings()
        self.container = self._build_layout()

    @property
    def is_open(self) -> bool:
        return self._is_open

    @property
    def state(self) -> ModelPickerState:
        return self._state

    def _get_visible_indices(self) -> tuple[list[int], bool]:
        return filter_items(self._items, self._search_buffer.text, matches_search_token)

    def _pointed_selector(self) -> str | None:
        indices, _ = self._get_visible_indices()
        if not indices:
            return None
        self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
        item = self._items[indices[self._pointed_at % len(indices)]]
        return item.value if item.selectable else None

    def _on_search_changed(self, _buf: Buffer) -> None:
        self._pointed_at = 0
        with contextlib.suppress(Exception):
            get_app().invalidate()

    def _confirm(self, event: KeyPressEvent, *, save_as_default: bool) -> None:
        selector = self._pointed_selector()
        if selector is None:
            return
        selection = self._state.selection(
            selector, save_as_default=save_as_default, remember_efforts=self._allow_save_default
        )
        self.close()
        if self._on_select is None:
            return
        result = self._on_select(selection)
        if hasattr(result, "__await__"):
            event.app.create_background_task(result)

    def _close_and_invoke_cancel(self, event: KeyPressEvent) -> None:
        self.close()
        if self._on_cancel is not None:
            result = self._on_cancel()
            if hasattr(result, "__await__"):
                event.app.create_background_task(result)

    def _build_key_bindings(self) -> KeyBindings:
        kb = KeyBindings()
        is_open = Condition(lambda: self._is_open)

        def move(delta: int) -> None:
            indices, _ = self._get_visible_indices()
            if not indices:
                return
            self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
            self._pointed_at = move_pointed_at(self._items, indices, self._pointed_at, delta)

        @kb.add(Keys.Down, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            move(+1)
            event.app.invalidate()

        @kb.add(Keys.Up, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            move(-1)
            event.app.invalidate()

        @kb.add(Keys.Left, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._state.step_effort(self._pointed_selector(), -1):
                self._rebuild_items()
                event.app.invalidate()

        @kb.add(Keys.Right, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._state.step_effort(self._pointed_selector(), +1):
                self._rebuild_items()
                event.app.invalidate()

        @kb.add(Keys.Tab, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._state.cycle_speed(self._pointed_selector()):
                self._rebuild_items()
                event.app.invalidate()

        @kb.add(Keys.Enter, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            self._confirm(event, save_as_default=False)

        @kb.add(Keys.ControlS, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._allow_save_default:
                self._confirm(event, save_as_default=True)

        @kb.add(Keys.Escape, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._search_buffer.text:
                self._search_buffer.reset(append_to_history=False)
                self._pointed_at = 0
                event.app.invalidate()
                return
            self._close_and_invoke_cancel(event)

        @kb.add(Keys.Backspace, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            if self._search_buffer.text:
                self._search_buffer.delete_before_cursor()
                event.app.invalidate()

        @kb.add(Keys.ControlL, filter=is_open, eager=True)
        @kb.add(Keys.ControlC, filter=is_open, eager=True)
        def _(event: KeyPressEvent) -> None:
            self._close_and_invoke_cancel(event)

        return kb

    def _columns(self) -> int:
        with contextlib.suppress(Exception):
            return max(40, get_app().output.get_size().columns - 4)
        return 80

    def _available_rows_for_footer(self) -> int:
        host_rows = _OVERLAY_FALLBACK_HOST_ROWS
        if self._get_reserved_rows is not None:
            with contextlib.suppress(Exception):
                host_rows = max(0, int(self._get_reserved_rows()))
        with contextlib.suppress(Exception):
            terminal_rows = get_app().output.get_size().rows
            # Leave at least 5 rows for frame borders (2) + header (1) + search (1) + 1 choice row.
            return max(0, terminal_rows - host_rows - 5)
        return 10

    def _footer_tokens(self) -> StyleAndTextTuples:
        budget = self._available_rows_for_footer()
        if budget <= 0:
            return []
        full = _build_footer_tokens(
            self._state,
            self._pointed_selector(),
            allow_save_default=self._allow_save_default,
            columns=self._columns(),
        )
        if _footer_row_count(full) <= budget:
            return full
        # On very short terminals, drop the extra blank lines / hints so the list keeps a visible row.
        compact = _stable_hint_tokens(
            self._state,
            self._state.info_for(self._pointed_selector()),
            allow_save_default=self._allow_save_default,
            columns=self._columns(),
        )
        if _footer_row_count(compact) <= budget:
            return compact
        return []

    def _build_layout(self) -> ConditionalContainer:
        def get_header_tokens() -> StyleAndTextTuples:
            return [("class:question", self._message + " ")]

        def get_choices_tokens() -> list[tuple[str, str]]:
            filter_text = self._search_buffer.text
            indices, matched = self._get_visible_indices()
            if indices:
                self._pointed_at = coerce_pointed_at_to_selectable(self._items, indices, self._pointed_at)
            return trim_trailing_newline(
                build_choices_tokens(
                    self._items,
                    indices,
                    self._pointed_at,
                    self._pointer,
                    empty_message="(no match)" if filter_text and not matched else "(no items)",
                )
            )

        def get_footer_height() -> int:
            return _footer_row_count(self._footer_tokens())

        def get_list_height() -> int:
            footer_rows = get_footer_height()
            chrome_rows = 4 + footer_rows  # borders (2) + header (1) + search (1) + footer
            host_rows = _OVERLAY_FALLBACK_HOST_ROWS
            if self._get_reserved_rows is not None:
                with contextlib.suppress(Exception):
                    host_rows = max(0, int(self._get_reserved_rows()))
            try:
                terminal_rows = get_app().output.get_size().rows
                cap = overlay_list_cap(
                    configured_height=self._list_height,
                    terminal_rows=terminal_rows,
                    overhead_rows=chrome_rows + host_rows,
                )
            except Exception:
                cap = self._list_height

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

        header_window = Window(
            FormattedTextControl(get_header_tokens),
            height=1,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
        )
        self._search_input_window, search_container = _build_compact_search_container(self._search_buffer)
        list_window = Window(
            FormattedTextControl(get_choices_tokens, focusable=True, modal=True),
            height=get_list_height,
            scroll_offsets=CENTERED_SCROLL_OFFSETS,
            allow_scroll_beyond_bottom=False,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
        )
        self._list_window = list_window
        footer_window = Window(
            FormattedTextControl(self._footer_tokens),
            height=get_footer_height,
            dont_extend_height=Always(),
            always_hide_cursor=Always(),
        )
        framed = build_rounded_frame(
            HSplit([header_window, search_container, list_window, footer_window], padding=0),
            padding_x=1,
        )
        return ConditionalContainer(content=framed, filter=Condition(lambda: self._is_open))

    def _rebuild_items(self) -> None:
        self._items = build_model_select_items(
            self._models,
            current_selector=self._current_selector,
            effort_for_selector=self._state.active_effort,
            speed_for_selector=self._state.active_speed,
        )

    def set_content(
        self,
        *,
        models: Sequence[ModelCatalogEntry],
        message: str = "Switch Model",
        initial_selector: str | None = None,
        initial_effort: str | None = None,
        initial_speed: str | None = None,
        initial_search_text: str | None = None,
        model_efforts: Mapping[str, EffortLevel] | None = None,
        allow_save_default: bool = True,
    ) -> None:
        self._message = message
        self._allow_save_default = allow_save_default
        self._models = list(models)
        self._current_selector = initial_selector
        self._state = ModelPickerState(
            build_model_option_infos(models),
            initial_efforts={initial_selector: initial_effort} if initial_selector and initial_effort else None,
            initial_speed=initial_speed,
            model_efforts=model_efforts,
        )
        self._rebuild_items()
        search = initial_search_text or ""
        self._search_buffer.set_document(Document(text=search, cursor_position=len(search)), bypass_readonly=True)
        self._pointed_at = 0
        if initial_selector is not None:
            indices, _ = self._get_visible_indices()
            for pos, full_idx in enumerate(indices):
                if self._items[full_idx].value == initial_selector:
                    self._pointed_at = pos
                    break

    def _min_required_rows(self) -> int:
        min_host_rows = 1 if self._get_reserved_rows is not None else 0
        return 4 + 1 + min_host_rows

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
            if self._search_input_window is not None:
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


# ---------------------------------------------------------------------------
# select_model_modal: standalone modal for /model, /sub-agent-model, and CLI
# ---------------------------------------------------------------------------


def select_model_modal(
    *,
    models: Sequence[ModelCatalogEntry],
    message: str = "Switch Model",
    pointer: str = "→",
    style: BaseStyle | None = None,
    initial_selector: str | None = None,
    initial_effort: str | None = None,
    initial_speed: str | None = None,
    initial_search_text: str | None = None,
    query_effort: str | None = None,
    model_efforts: Mapping[str, EffortLevel] | None = None,
    highlighted_selectors: set[str] | None = None,
    leading_items: list[SelectItem[str]] | None = None,
    allow_save_default: bool = True,
    closed: Event | None = None,
) -> ModelSelectionResult | None:
    """Standalone modal Switch Model picker with identical controls to ModelSelectOverlay."""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        return None

    model_list = list(models)
    options = build_model_option_infos(model_list)
    initial_efforts = {initial_selector: initial_effort} if initial_selector and initial_effort else {}
    query = (initial_search_text or "").casefold()
    query_efforts = {
        o.selector: query_effort
        for o in options.values()
        if query_effort is not None and query in (o.selector.casefold(), o.model_name.casefold())
    }
    state = ModelPickerState(
        options,
        initial_efforts=initial_efforts,
        query_efforts=query_efforts,
        initial_speed=initial_speed,
        model_efforts=model_efforts,
    )

    def build_items() -> list[SelectItem[str]]:
        built = build_model_select_items(
            model_list,
            highlighted_selectors=highlighted_selectors,
            current_selector=initial_selector,
            effort_for_selector=state.active_effort,
            speed_for_selector=state.active_speed,
        )
        if leading_items:
            return [*leading_items, *built]
        return built

    items = build_items()
    if not items:
        return None
    pointed_at = 0
    initial_search = initial_search_text or ""
    search_buffer = Buffer(document=Document(text=initial_search, cursor_position=len(initial_search)))

    def get_visible_indices() -> tuple[list[int], bool]:
        return filter_items(items, search_buffer.text, matches_search_token)

    def pointed_selector() -> str | None:
        nonlocal pointed_at
        indices, _ = get_visible_indices()
        if not indices:
            return None
        pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        item = items[indices[pointed_at % len(indices)]]
        return item.value if item.selectable else None

    if initial_selector is not None:
        indices, _ = get_visible_indices()
        for pos, full_idx in enumerate(indices):
            if items[full_idx].value == initial_selector:
                pointed_at = pos
                break

    def on_search_changed(_buf: Buffer) -> None:
        nonlocal pointed_at
        pointed_at = 0
        with contextlib.suppress(Exception):
            get_app().invalidate()

    search_buffer.on_text_changed += on_search_changed

    def footer_tokens() -> StyleAndTextTuples:
        cols = shutil.get_terminal_size((80, 24)).columns
        with contextlib.suppress(Exception):
            cols = get_app().output.get_size().columns
        return _build_footer_tokens(
            state,
            pointed_selector(),
            allow_save_default=allow_save_default,
            columns=max(40, cols - 2),
        )

    def get_choices_tokens() -> list[tuple[str, str]]:
        nonlocal pointed_at
        filter_text = search_buffer.text
        indices, matched = get_visible_indices()
        if indices:
            pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        return trim_trailing_newline(
            build_choices_tokens(
                items,
                indices,
                pointed_at,
                pointer,
                empty_message="(no match)" if filter_text and not matched else "(no items)",
            )
        )

    def list_max_height() -> Dimension:
        rows = shutil.get_terminal_size((80, 24)).lines
        footer_rows = _footer_row_count(footer_tokens())
        reserved = 4 + footer_rows + _MODAL_EXTRA_BUFFER_ROWS
        preferred = max(_MODAL_LIST_MIN_ROWS, rows - reserved)
        return Dimension(max=min(preferred, max(1, rows - footer_rows - 4)))

    kb = KeyBindings()

    @kb.add(Keys.ControlC, eager=True)
    @kb.add(Keys.ControlQ, eager=True)
    def _(event: KeyPressEvent) -> None:
        event.app.exit(result=None)

    @kb.add(Keys.Down, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal pointed_at
        indices, _ = get_visible_indices()
        if not indices:
            return
        pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        pointed_at = move_pointed_at(items, indices, pointed_at, +1)
        event.app.invalidate()

    @kb.add(Keys.Up, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal pointed_at
        indices, _ = get_visible_indices()
        if not indices:
            return
        pointed_at = coerce_pointed_at_to_selectable(items, indices, pointed_at)
        pointed_at = move_pointed_at(items, indices, pointed_at, -1)
        event.app.invalidate()

    @kb.add(Keys.Left, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal items
        if state.step_effort(pointed_selector(), -1):
            items = build_items()
            event.app.invalidate()

    @kb.add(Keys.Right, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal items
        if state.step_effort(pointed_selector(), +1):
            items = build_items()
            event.app.invalidate()

    @kb.add(Keys.Tab, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal items
        if state.cycle_speed(pointed_selector()):
            items = build_items()
            event.app.invalidate()

    @kb.add(Keys.Enter, eager=True)
    def _(event: KeyPressEvent) -> None:
        selector = pointed_selector()
        if selector is None:
            return
        event.app.exit(result=state.selection(selector, save_as_default=False, remember_efforts=allow_save_default))

    @kb.add(Keys.ControlS, eager=True)
    def _(event: KeyPressEvent) -> None:
        if not allow_save_default:
            return
        selector = pointed_selector()
        if selector is None:
            return
        event.app.exit(result=state.selection(selector, save_as_default=True))

    @kb.add(Keys.Escape, eager=True)
    def _(event: KeyPressEvent) -> None:
        nonlocal pointed_at
        if search_buffer.text:
            search_buffer.reset(append_to_history=False)
            pointed_at = 0
            event.app.invalidate()
            return
        event.app.exit(result=None)

    top_spacer = Window(
        FormattedTextControl([("", "")]), height=1, dont_extend_height=Always(), always_hide_cursor=Always()
    )
    header_window = Window(
        FormattedTextControl(lambda: [("class:question", message + " ")]),
        height=1,
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
    )
    search_input_window, search_container = _build_compact_search_container(search_buffer)
    list_window = Window(
        FormattedTextControl(get_choices_tokens),
        scroll_offsets=CENTERED_SCROLL_OFFSETS,
        allow_scroll_beyond_bottom=False,
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
        height=list_max_height,
    )
    footer_window = Window(
        FormattedTextControl(footer_tokens),
        height=lambda: _footer_row_count(footer_tokens()),
        dont_extend_height=Always(),
        always_hide_cursor=Always(),
    )

    base_style = get_base_style()
    merged_style = merge_styles([base_style, style] if style is not None else [base_style])

    app: Application[ModelSelectionResult | None] = create_modal_application(
        lambda: Application(
            layout=Layout(
                HSplit([top_spacer, header_window, search_container, list_window, footer_window]),
                focused_element=search_input_window,
            ),
            key_bindings=merge_key_bindings([load_key_bindings(), kb]),
            style=merged_style,
            mouse_support=False,
            full_screen=False,
            erase_when_done=True,
            color_depth=ColorDepth.TRUE_COLOR,
        )
    )
    app.renderer.cpr_not_supported_callback = lambda: None
    return run_modal(app, closed)
