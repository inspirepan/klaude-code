from __future__ import annotations

import io

import pytest
from prompt_toolkit.data_structures import Size
from prompt_toolkit.formatted_text import StyleAndTextTuples, fragment_list_width
from prompt_toolkit.layout.utils import explode_text_fragments
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.renderer import print_formatted_text
from prompt_toolkit.styles import Style
from prompt_toolkit.utils import get_cwidth

from klaude_code.tui.input.completion_menu import (
    _trim_formatted_text_with_ellipsis,  # pyright: ignore[reportPrivateUsage]
)


def _render_fragments(text: StyleAndTextTuples) -> str:
    return "".join(fragment[1] for fragment in text)


def test_trim_formatted_text_uses_unicode_ellipsis() -> None:
    text, width = _trim_formatted_text_with_ellipsis([("", "abcdefgh")], 5)
    rendered = _render_fragments(text)

    assert rendered == "abcd…"
    assert width == 5


def test_trim_formatted_text_keeps_text_when_width_is_enough() -> None:
    text, width = _trim_formatted_text_with_ellipsis([("", "abc")], 5)
    rendered = _render_fragments(text)

    assert rendered == "abc"
    assert width == 3


@pytest.mark.parametrize("max_width", [0, 1, 8, 9, 10, 11, 13, 16, 40])
def test_span_truncation_preserves_character_style_and_terminal_bytes(max_width: int) -> None:
    handler = lambda _event: None  # noqa: E731
    fragments: StyleAndTextTuples = [
        ("class:meta", "src/tui/"),
        ("class:name", "中文e\u0301-文件.py", handler),
        ("class:meta", "\t trailing"),
    ]

    expected_width = fragment_list_width(fragments)
    expected = fragments
    if max_width < expected_width:
        expected = []
        remaining = max(0, max_width - 1)
        if max_width > 0:
            for item in explode_text_fragments(fragments):
                width = get_cwidth(item[1])
                if width > remaining:
                    break
                expected.append(item)
                remaining -= width
            expected.append(("", "…"))
        expected_width = max_width - remaining

    def ansi(text: StyleAndTextTuples) -> str:
        out = io.StringIO()
        output = Vt100_Output(out, lambda: Size(rows=10, columns=80), term="xterm-256color")
        style = Style.from_dict({"meta": "ansibrightblack", "name": "ansicyan bold"})
        print_formatted_text(output, text, style)
        return out.getvalue()

    actual, actual_width = _trim_formatted_text_with_ellipsis(fragments, max_width)
    assert actual_width == expected_width
    assert explode_text_fragments(actual) == explode_text_fragments(expected)
    assert ansi(actual) == ansi(expected)
