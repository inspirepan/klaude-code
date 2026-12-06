"""Inline keyboard and command reference for the prompt application."""

from collections.abc import Callable
from contextlib import suppress

from prompt_toolkit.application.current import get_app
from prompt_toolkit.filters import Condition
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, Dimension, FormattedTextControl, Window

from klaude_code.tui.input.pt_theme import CLASS_LINES, CLASS_META
from klaude_code.tui.layout import L0_CONTENT_PAD

_SECTIONS = (
    (
        "Input & Editing",
        (
            ("enter", "send · next step while running"),
            ("alt-enter", "queue for task end while running"),
            ("shift-enter / ctrl-j", "insert a newline"),
            ("ctrl-g", "open external editor"),
            ("ctrl-r", "search input history"),
            ("ctrl-v", "paste image"),
            ("ctrl-x / ctrl-c", "clear input · ctrl-_ to undo"),
        ),
    ),
    (
        "Navigation & Modes",
        (
            ("tab", "toggle side question while busy"),
            ("shift-tab", "cycle reasoning effort"),
            ("ctrl-l", "switch model & effort"),
            ("ctrl-o", "toggle expanded view"),
            ("ctrl-t", "fold or expand diffs & summaries"),
            ("esc / esc×2", "interrupt / rewind"),
            ("↑ (empty) / alt-↑", "move queued messages to input"),
        ),
    ),
    (
        "Prefixes & Commands",
        (
            ("@", "reference files"),
            ("/ · //", "commands · skills"),
            ("! · ?", "shell · shortcut help"),
        ),
    ),
)
_KEY_COLUMN_WIDTH = 22
_FULL_HEIGHT = 1 + sum(1 + len(rows) for _, rows in _SECTIONS)
_NON_KEY_EVENTS = {Keys.CPRResponse, Keys.Vt100MouseEvent, Keys.WindowsMouseEvent, Keys.Ignore, Keys.Any}


class ShortcutHelpOverlay:
    """A dismissible, one-page reference inside an existing prompt_toolkit layout."""

    def __init__(self, *, get_reserved_rows: Callable[[], int] | None = None) -> None:
        self._is_open = False
        self._previous_window: Window | None = None
        self._get_reserved_rows = get_reserved_rows
        visible = Condition(lambda: self.is_open)
        self.key_bindings = KeyBindings()

        def dismiss(_event: KeyPressEvent) -> None:
            self.close()

        self.key_bindings.add(Keys.Any, filter=visible)(dismiss)
        # Exact bindings win over a wildcard, including eager prompt shortcuts.
        for key in Keys:
            if key not in _NON_KEY_EVENTS:
                self.key_bindings.add(key, filter=visible, eager=key != Keys.Escape)(dismiss)
        for key in ("?", "q"):
            self.key_bindings.add(key, filter=visible, eager=True)(dismiss)
        # Alt chords can arrive as Escape followed by a second keypress.
        for key in (Keys.Any, Keys.Enter, Keys.Up, Keys.Down, Keys.Escape):
            self.key_bindings.add(Keys.Escape, key, filter=visible, eager=True)(dismiss)

        self._window = Window(
            FormattedTextControl(self._fragments, focusable=True, key_bindings=self.key_bindings, modal=True),
            height=self._height,
            wrap_lines=False,
            always_hide_cursor=True,
        )
        self.container = ConditionalContainer(self._window, filter=visible)

    @property
    def is_open(self) -> bool:
        return self._is_open

    def open(self) -> None:
        if self._is_open:
            return
        self._is_open = True
        app = get_app()
        self._previous_window = app.layout.current_window
        with suppress(ValueError):
            app.layout.focus(self._window)
        app.invalidate()

    def close(self) -> None:
        if not self._is_open:
            return
        self._is_open = False
        app = get_app()
        if self._previous_window is not None:
            with suppress(ValueError):
                app.layout.focus(self._previous_window)
            self._previous_window = None
        app.invalidate()

    def _available_rows(self) -> int:
        reserved = self._get_reserved_rows() if self._get_reserved_rows is not None else 3
        return max(0, min(_FULL_HEIGHT, get_app().output.get_size().rows - max(0, reserved)))

    def _height(self) -> Dimension:
        rows = self._available_rows()
        return Dimension(min=0, preferred=rows, max=rows)

    def _fragments(self) -> FormattedText:
        available = self._available_rows()
        if available == 0:
            return FormattedText([])

        rows: list[list[tuple[str, str]]] = []
        for heading, entries in _SECTIONS:
            rows.append([("class:accent.green", L0_CONTENT_PAD + heading)])
            for key, action in entries:
                rows.append(
                    [
                        ("class:accent.blue", L0_CONTENT_PAD + key.ljust(_KEY_COLUMN_WIDTH)),
                        (CLASS_LINES, "│ "),
                        ("class:text", action),
                    ]
                )

        fragments = FormattedText([])
        for row in rows[: available - 1]:
            fragments.extend(row)
            fragments.append(("", "\n"))
        hint = "… · any key to close" if available < _FULL_HEIGHT else "any key to close"
        fragments.append((CLASS_META, L0_CONTENT_PAD + hint))
        return fragments
