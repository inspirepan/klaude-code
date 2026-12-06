import asyncio
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Size
from prompt_toolkit.document import Document
from prompt_toolkit.input import DummyInput, create_pipe_input
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent, merge_key_bindings
from prompt_toolkit.layout import BufferControl, FormattedTextControl, HSplit, Layout, Window
from prompt_toolkit.output import DummyOutput

from klaude_code.tui.input.shortcut_overlay import ShortcutHelpOverlay
from klaude_code.tui.layout import L0_CONTENT_PAD


class SizedOutput(DummyOutput):
    rows = 30

    def get_size(self) -> Size:
        return Size(rows=self.rows, columns=80)


def test_overlay_visibility_and_focus_follow_open_close() -> None:
    overlay = ShortcutHelpOverlay()
    editor = Window(BufferControl())
    app: Application[None] = Application(
        layout=Layout(HSplit([overlay.container, editor]), focused_element=editor),
        input=DummyInput(),
        output=DummyOutput(),
    )

    with set_app(app):
        assert not overlay.is_open
        assert not overlay.container.filter()
        overlay.open()
        overlay.open()
        assert overlay.is_open
        assert overlay.container.filter()
        assert app.layout.current_window is overlay.container.content

        overlay.close()
        overlay.close()
        assert not overlay.is_open
        assert not overlay.container.filter()
        assert app.layout.current_window is editor


@pytest.mark.parametrize("dismissal", [b"\x1b", b"?", b"\r", b"q", b"\x03", b"x", b"\t", b"\x18", b"\x1b\r"])
def test_dismiss_key_never_enters_or_submits_prompt(dismissal: bytes) -> None:
    overlay = ShortcutHelpOverlay()
    host_action = Mock()
    host_bindings = KeyBindings()

    @host_bindings.add("enter", eager=True)
    @host_bindings.add("escape", "enter", eager=True)
    @host_bindings.add("?", eager=True)
    @host_bindings.add("c-c", eager=True)
    @host_bindings.add("c-x", eager=True)
    @host_bindings.add("tab", eager=True)
    def competing_host_binding(_event: KeyPressEvent) -> None:
        host_action()

    async def run() -> None:
        buffer = Buffer(document=Document("draft", cursor_position=2))
        editor = Window(BufferControl(buffer=buffer))
        with create_pipe_input() as pipe:
            app: Application[None] = Application(
                layout=Layout(HSplit([overlay.container, editor]), focused_element=editor),
                key_bindings=merge_key_bindings([host_bindings, overlay.key_bindings]),
                input=pipe,
                output=DummyOutput(),
            )
            app.ttimeoutlen = app.timeoutlen = 0.01
            typed_after_close = False

            def after_render(_app: Application[None]) -> None:
                nonlocal typed_after_close
                if not overlay.is_open and not typed_after_close:
                    typed_after_close = True
                    pipe.send_text("z")

            def after_key_press(_sender: object) -> None:
                if typed_after_close:
                    app.exit()

            def open_and_send_key() -> None:
                overlay.open()
                pipe.send_bytes(dismissal)

            app.after_render += after_render
            app.key_processor.after_key_press += after_key_press
            await asyncio.wait_for(app.run_async(pre_run=open_and_send_key), timeout=2)

        host_action.assert_not_called()
        assert not overlay.is_open
        assert buffer.text == "drzaft"
        assert app.layout.current_window is editor

    asyncio.run(run())


def test_overlay_renders_on_the_grid_and_yields_rows_to_the_prompt() -> None:
    output = SizedOutput()
    reserved_rows = 4
    overlay = ShortcutHelpOverlay(get_reserved_rows=lambda: reserved_rows)
    editor = Window(FormattedTextControl("draft", focusable=True), height=lambda: reserved_rows)
    app: Application[None] = Application(
        layout=Layout(HSplit([overlay.container, editor]), focused_element=editor),
        input=DummyInput(),
        output=output,
        full_screen=True,
    )

    def render() -> list[str]:
        app.render_counter += 1
        app.renderer.render(app, app.layout)
        screen = app.renderer.last_rendered_screen
        assert screen is not None
        return ["".join(row[col].char for col in range(80)).rstrip() for _, row in sorted(screen.data_buffer.items())]

    with set_app(app):
        overlay.open()
        lines = render()
        assert lines[0] == L0_CONTENT_PAD + "Input & Editing"
        assert L0_CONTENT_PAD + "Navigation & Modes" in lines
        assert L0_CONTENT_PAD + "Prefixes & Commands" in lines
        key_rows = [line for line in lines if "│" in line]
        assert len(key_rows) == 17
        assert all(line.startswith(L0_CONTENT_PAD) for line in key_rows)
        assert len({line.index("│") for line in key_rows}) == 1
        assert any("ctrl-o" in line and "toggle expanded view" in line for line in key_rows)
        assert any("ctrl-t" in line and "fold or expand diffs & summaries" in line for line in key_rows)
        assert key_rows[0].index("│") % 2 == 0
        assert L0_CONTENT_PAD + "any key to close" in lines

        output.rows = 6
        lines = render()
        assert lines[:3] == [L0_CONTENT_PAD + "Input & Editing", L0_CONTENT_PAD + "… · any key to close", "draft"]
        assert all("Window too small" not in line for line in lines)

        reserved_rows = 6
        assert render()[0] == "draft"
