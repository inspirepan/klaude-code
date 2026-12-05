"""Highlight editor syntax and fold attachment paths in the display."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import NamedTuple, override

from prompt_toolkit.formatted_text import StyleAndTextTuples
from prompt_toolkit.formatted_text.utils import fragment_list_to_text
from prompt_toolkit.layout.processors import Processor, Transformation, TransformationInput
from prompt_toolkit.layout.utils import explode_text_fragments

from klaude_code.protocol.input_syntax import INLINE_RENDER_PATTERN
from klaude_code.tui.command import get_command_names
from klaude_code.tui.input.images import IMAGE_MARKER_RE, parse_image_marker_path
from klaude_code.tui.input.paste import PASTE_MARKER_RE

_MARKER_RE = re.compile(f"(?:{PASTE_MARKER_RE.pattern})|(?:{IMAGE_MARKER_RE.pattern})")
_COMMAND_RE = re.compile(r"^\s*/(?P<name>[^\s/]+)")
_MARKER_STYLE = "class:input.marker"


class _Edit(NamedTuple):
    start: int
    end: int
    text: str


def _marker_edits(marker: re.Match[str], cursor: int | None) -> Iterator[_Edit]:
    # Reveal the original offsets when the caret enters a folded marker.
    if cursor is not None and marker.start() < cursor < marker.end():
        return
    closing_bracket = marker.end() - 1
    raw_path = marker.group("path")
    if raw_path is not None:
        path = parse_image_marker_path(raw_path)
        basename = path.replace("\\", "/").rsplit("/", 1)[-1]
        if not basename:
            yield _Edit(marker.start() + len("[image"), closing_bracket, " #1")
            return
        basename_start = marker.start("path") + raw_path.rfind(basename)
        yield _Edit(marker.start() + len("[image"), basename_start, ": ")
        retained_end = basename_start + len(basename)
    else:
        retained_end = marker.end("id")
        if marker.group("meta") is not None:
            meta_start = marker.start("meta")
            yield _Edit(meta_start - 1, meta_start, " · ")
            retained_end = marker.end("meta")
    if retained_end < closing_bracket:
        yield _Edit(retained_end, closing_bracket, "")


def _iter_markers(line: str) -> Iterator[re.Match[str]]:
    """Scan paste/image markers in linear time, even on unclosed brackets."""
    pos = 0
    length = len(line)
    while pos < length:
        bracket = line.find("[", pos)
        if bracket < 0:
            return
        if line.startswith('[image "', bracket):
            close_quote = line.find('"]', bracket + len('[image "'))
            if close_quote < 0:
                return
            close = close_quote + 1
        elif line.startswith("[paste ", bracket) or line.startswith("[image ", bracket):
            close = line.find("]", bracket + 1)
            if close < 0:
                return
        else:
            pos = bracket + 1
            continue
        match = _MARKER_RE.match(line, bracket, close + 1)
        if match is not None:
            yield match
            pos = close + 1
        else:
            pos = bracket + 1


def snap_out_of_folded_marker(line: str, current_col: int, target_col: int, *, delta_visible_y: int) -> int:
    """Keep vertical cursor movement from entering and expanding a folded marker."""
    for marker in _iter_markers(line):
        start, end = marker.start(), marker.end()
        if start < target_col < end:
            if start < current_col < end:
                return target_col
            if delta_visible_y < 0:
                return start if start != current_col else end
            return end if end != current_col else start
    return target_col


def fold_input_markers(line: str, cursor: int | None = None) -> str:
    """Return the same visible text used for the editor's height estimate."""
    parts: list[str] = []
    start = 0
    for marker in _iter_markers(line):
        for edit in _marker_edits(marker, cursor):
            parts.extend((line[start : edit.start], edit.text))
            start = edit.end
    return "".join((*parts, line[start:])) if parts else line


def _fold_fragments(fragments: StyleAndTextTuples, edits: list[_Edit]) -> Transformation:
    output: StyleAndTextTuples = []
    source_columns: list[int] = []
    display_columns: list[int] = []
    source_pos = display_pos = 0

    def keep_until(end: int) -> None:
        nonlocal source_pos, display_pos
        count = end - source_pos
        output.extend(fragments[source_pos:end])
        source_columns.extend(range(display_pos, display_pos + count))
        display_columns.extend(range(source_pos, end))
        source_pos = end
        display_pos += count

    for edit in edits:
        keep_until(edit.start)
        source_length = edit.end - edit.start
        display_length = len(edit.text)
        if edit.text:
            output.append((fragments[edit.start][0], edit.text))
        # Columns are character offsets. Kept characters map exactly, and
        # replaced punctuation maps within its span; hidden text shares an edge.
        source_columns.extend(display_pos + i * display_length // source_length for i in range(source_length))
        rounding = display_length - 1 if display_length <= source_length else 0
        display_columns.extend(
            source_pos + (i * source_length + rounding) // display_length for i in range(display_length)
        )
        source_pos = edit.end
        display_pos += display_length
    keep_until(len(fragments))

    def source_to_display(col: int) -> int:
        return col if col < 0 else source_columns[col] if col < source_pos else col + display_pos - source_pos

    def display_to_source(col: int) -> int:
        return col if col < 0 else display_columns[col] if col < display_pos else col + source_pos - display_pos

    return Transformation(output, source_to_display=source_to_display, display_to_source=display_to_source)


class InputHighlightProcessor(Processor):
    def __init__(self) -> None:
        self._command_names = get_command_names()

    @override
    def apply_transformation(self, transformation_input: TransformationInput) -> Transformation:
        ti = transformation_input
        text = fragment_list_to_text(ti.fragments)
        spans: list[tuple[int, int, str]] = []
        bash_mode = ti.document.text.startswith(("!", "！"))
        if ti.lineno == 0:
            if bash_mode:
                spans.append((0, 1, "class:prompt.bash"))
            elif (command := _COMMAND_RE.match(text)) and command["name"] in self._command_names:
                spans.append((command.start("name") - 1, command.end(), "class:input.slash"))

        if not bash_mode:
            for match in INLINE_RENDER_PATTERN.finditer(text):
                style = "class:input.skill" if match["skill_token"] is not None else "class:input.at"
                spans.append((*match.span("token"), style))

        edits: list[_Edit] = []
        cursor = None
        if ti.lineno == ti.document.cursor_position_row:
            cursor = ti.source_to_display(ti.document.cursor_position_col)
        for marker in _iter_markers(text):
            spans.append((*marker.span(), _MARKER_STYLE))
            edits.extend(_marker_edits(marker, cursor))
        if not spans:
            return Transformation(ti.fragments)

        fragments: StyleAndTextTuples = list(explode_text_fragments(ti.fragments))
        for start, end, style in spans:
            for i in range(start, end):
                match fragments[i]:
                    case (old_style, char, mouse_handler):
                        fragments[i] = (f"{old_style} {style}", char, mouse_handler)
                    case (old_style, char):
                        fragments[i] = (f"{old_style} {style}", char)
        return _fold_fragments(fragments, edits) if edits else Transformation(fragments)
