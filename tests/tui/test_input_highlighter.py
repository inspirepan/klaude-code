from __future__ import annotations

import asyncio

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import set_app
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.data_structures import Point
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.input import DummyInput
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import BufferControl
from prompt_toolkit.layout.mouse_handlers import MouseHandlers
from prompt_toolkit.layout.processors import Transformation, TransformationInput
from prompt_toolkit.layout.screen import Screen, WritePosition
from prompt_toolkit.mouse_events import MouseButton, MouseEvent, MouseEventType
from prompt_toolkit.output import DummyOutput

from klaude_code.tui.input.input_highlighter import InputHighlightProcessor, fold_input_markers


def _highlight(document: Document, lineno: int = 0) -> Transformation:
    return InputHighlightProcessor().apply_transformation(
        TransformationInput(
            buffer_control=BufferControl(buffer=Buffer(document=document)),
            document=document,
            lineno=lineno,
            source_to_display=lambda column: column,
            fragments=[("", document.lines[lineno])],
            width=80,
            height=1,
        )
    )


def _styled(transformed: Transformation, style: str) -> str:
    return "".join(fragment[1] for fragment in transformed.fragments if style in fragment[0].split())


def test_highlights_command_and_inline_tokens_with_transcript_syntax() -> None:
    first = '/status 检查@"路径 空格.txt" 和 @notes.md /skill:review //skill:publish'
    document = Document(first + "\n/status @extra.txt")
    transformed = _highlight(document)
    assert fragment_list_to_text(transformed.fragments) == first
    assert _styled(transformed, "class:input.slash") == "/status"
    assert _styled(transformed, "class:input.at") == '@"路径 空格.txt"@notes.md'
    assert _styled(transformed, "class:input.skill") == "/skill:review//skill:publish"
    assert _styled(_highlight(document, lineno=1), "class:input.slash") == ""
    assert _styled(_highlight(Document("/not-a-command")), "class:input.slash") == ""
    assert _styled(_highlight(Document("name@example.net")), "class:input.at") == ""
    for position in range(len(first) + 1):
        assert transformed.display_to_source(transformed.source_to_display(position)) == position


@pytest.mark.parametrize("prefix", ["!", "！"])
def test_bash_highlights_first_line_prefix(prefix: str) -> None:
    transformed = _highlight(Document(f"{prefix}echo @file"))
    assert _styled(transformed, "class:prompt.bash") == prefix
    assert _styled(transformed, "class:input.at") == ""


@pytest.mark.parametrize(
    ("paste", "paste_label", "image", "image_label", "head", "tail"),
    [
        (
            "[paste #1 +42 lines: /var/tmp/paste-abc.txt]",
            "[paste #1 · +42 lines]",
            "[image /var/tmp/path/screen.png]",
            "[image: screen.png]",
            "before ",
            " after",
        ),
        (
            "[paste #12 2500 chars: /临时目录/粘贴.txt]",
            "[paste #12 · 2500 chars]",
            '[image "/图片目录/截图 两张.png"]',
            "[image: 截图 两张.png]",
            "左边 ",
            " 右边",
        ),
    ],
)
def test_folded_markers_map_visible_offsets_and_keep_the_original_buffer(
    paste: str, paste_label: str, image: str, image_label: str, head: str, tail: str
) -> None:
    source = head + paste + " / " + image + tail
    visible = head + paste_label + " / " + image_label + tail
    document = Document(source)
    transformed = _highlight(document)
    display = fragment_list_to_text(transformed.fragments)
    assert display == fold_input_markers(source) == visible
    assert document.text == source
    assert _styled(transformed, "class:input.marker") == paste_label + image_label

    for block in (head, "[paste #", " lines" if "lines" in source else " chars", "] / [image", image_label[8:], tail):
        source_pos = source.index(block) if block in source else source.index(block.rstrip("]"))
        display_pos = display.index(block)
        count = len(block) if block in source else len(block) - 1
        assert [transformed.source_to_display(source_pos + i) for i in range(count)] == list(
            range(display_pos, display_pos + count)
        )
        assert [transformed.display_to_source(display_pos + i) for i in range(count)] == list(
            range(source_pos, source_pos + count)
        )

    paste_end = len(head) + len(paste)
    display_paste_end = len(head) + len(paste_label)
    assert transformed.source_to_display(paste_end - 1) == display_paste_end - 1
    assert transformed.display_to_source(display_paste_end - 1) == paste_end - 1
    assert transformed.source_to_display(len(source)) == len(display)
    assert transformed.display_to_source(len(display)) == len(source)
    extra_paste_columns = set(range(display.index(" · ") + 1, display.index(" · ") + 3))
    for col in range(len(display) + 1):
        if col not in extra_paste_columns:
            assert transformed.source_to_display(transformed.display_to_source(col)) == col

    # Editing inside either marker reveals every hidden position in that marker.
    for start, marker in ((len(head), paste), (source.index(image), image)):
        editing = _highlight(Document(source, cursor_position=start + len(marker) // 2))
        editing_display = fragment_list_to_text(editing.fragments)
        assert marker in editing_display
        display_start = editing_display.index(marker)
        for offset in range(len(marker) + 1):
            assert editing.source_to_display(start + offset) == display_start + offset
            assert editing.display_to_source(display_start + offset) == start + offset


def test_image_without_basename_has_a_short_label() -> None:
    transformed = _highlight(Document("[image /]"))
    assert fragment_list_to_text(transformed.fragments) == "[image #1]"
    assert _styled(transformed, "class:input.marker") == "[image #1]"


def test_mouse_places_cursor_after_a_wrapped_cjk_marker() -> None:
    async def run() -> None:
        text = '左 [image "/临时/目录/截图.png"] 右'
        buffer = Buffer(document=Document(text))
        window = Window(
            BufferControl(buffer=buffer, input_processors=[InputHighlightProcessor()]),
            wrap_lines=True,
        )
        app: Application[None] = Application(layout=Layout(window), input=DummyInput(), output=DummyOutput())
        screen = Screen()
        mouse_handlers = MouseHandlers()
        with set_app(app):
            try:
                window.write_to_screen(screen, mouse_handlers, WritePosition(0, 0, 14, 4), "", False, None)
                position = next(
                    Point(x=x, y=y)
                    for y, row in screen.data_buffer.items()
                    for x, cell in row.items()
                    if cell.char == "右"
                )
                assert position.y > 0
                mouse_handlers.mouse_handlers[position.y][position.x](
                    MouseEvent(position, MouseEventType.MOUSE_DOWN, MouseButton.LEFT, frozenset())
                )
                assert buffer.document == Document(text, cursor_position=text.index("右"))
            finally:
                await app.cancel_and_wait_for_background_tasks()

    asyncio.run(run())
