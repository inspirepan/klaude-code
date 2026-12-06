import json
import os
from pathlib import Path
from typing import Any, Literal, cast

from rich import box
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.constrain import Constrain
from rich.measure import Measurement
from rich.padding import Padding
from rich.panel import Panel
from rich.style import Style, StyleType
from rich.text import Text

from klaude_code.const import DIFF_MAX_RENDER_WIDTH, INVALID_TOOL_CALL_MAX_LENGTH
from klaude_code.protocol import tools
from klaude_code.protocol.sub_agent import is_sub_agent_tool as _is_sub_agent_tool
from klaude_code.tui.components.common import (
    create_grid,
    shorten_path,
    truncate_head_lines,
    truncate_middle,
    truncate_middle_lines,
)
from klaude_code.tui.components.rich.quote import Quote, TreeQuote
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.layout import GUTTER_WIDTH, INDENT_STEP, L1_CONTENT_INDENT, L1_MARK_INDENT
from klaude_code.tui.transcript_detail import Detail
from klaude_code.tui.workspace import active_work_dir

# Tool markers (Unicode symbols for UI display)
MARK_GENERIC = "\u2692"
MARK_BASH = "$"
MARK_PLAN = "\u25c8"
MARK_READ = "\u2192"
MARK_LOOK_AT = "\u25ce"
MARK_EDIT = "\u00b1"
MARK_WRITE = "+"
MARK_WEB_FETCH = "\u2192"
MARK_WEB_SEARCH = "\u2731"
MARK_QUESTION = "\u25c9"
# Input the system fills back in (a background result, a peer message), as opposed
# to a call the agent made: `$ Shell` is a call, `› Shell` is its later report.
MARK_CALLBACK = "\u203a"

BASH_TOOL_CALL_DIVIDER_THRESHOLD = 10
BASH_TOOL_CALL_DIVIDER_WIDTH = 12
FULL_TOOL_RESULT_MAX_LINES = 10
SUB_AGENT_FULL_TOOL_RESULT_MAX_LINES = 6

# The tool block sits one level below the assistant narration: the assistant's
# bullet occupies column 0 and its prose column 2, so tool marks start at column 2.
TOOL_GROUP_INDENT = L1_MARK_INDENT
# Pads short tool names ("Bash", "Read") so the subject column lines up across rows.
# Longer names put their subject on the next line at the same column.
TOOL_NAME_COLUMN_WIDTH = 6
# Column where a tool's subject (command, path, query) starts: group indent, the
# "$ " mark, the name column, and the grid's cell padding. Textual tool output
# lines up here too, directly under the arguments it came from.
TOOL_SUBJECT_INDENT = TOOL_GROUP_INDENT + GUTTER_WIDTH + TOOL_NAME_COLUMN_WIDTH + 2
# Block-level results (panels) stay shallower: their border already sets them
# apart, and a deep indent would just eat width.
TOOL_RESULT_INDENT = L1_CONTENT_INDENT
BASH_OUTPUT_LEFT_PADDING = TOOL_SUBJECT_INDENT
# Below this, the indent gives way rather than squeezing content to nothing.
MIN_INDENTED_CONTENT_WIDTH = 8

# Shared by Bash commands and shell completion statuses.
BASH_DESCRIPTION_COLUMN_WIDTH = 32
BASH_COMMAND_MIN_WIDTH = 8
BASH_DESCRIPTION_MIN_TERMINAL_WIDTH = TOOL_SUBJECT_INDENT + BASH_DESCRIPTION_COLUMN_WIDTH + 1 + BASH_COMMAND_MIN_WIDTH

ToolResultStatus = Literal["success", "error", "aborted"]


class AdaptiveIndent:
    """Left indent that yields on narrow terminals instead of crushing the content."""

    def __init__(self, renderable: RenderableType, indent: int, *, shared_indent: int = 0) -> None:
        self.renderable = renderable
        self.indent = indent
        self.shared_indent = shared_indent

    def _effective_indent(self, max_width: int) -> int:
        # A surrounding gutter already occupies part of the original margin.
        available_width = max_width + self.shared_indent
        available_indent = (available_width - MIN_INDENTED_CONTENT_WIDTH) // INDENT_STEP * INDENT_STEP
        return max(0, min(self.indent, available_indent) - self.shared_indent)

    def __rich_console__(self, console: "Console", options: "ConsoleOptions") -> "RenderResult":
        padded = Padding(self.renderable, (0, 0, 0, self._effective_indent(options.max_width)), expand=False)
        yield from console.render(padded, options)

    def __rich_measure__(self, console: "Console", options: "ConsoleOptions") -> Measurement:
        indent = self._effective_indent(options.max_width)
        inner = Measurement.get(console, options.update(width=max(1, options.max_width - indent)), self.renderable)
        return Measurement(
            min(options.max_width, inner.minimum + indent),
            min(options.max_width, inner.maximum + indent),
        )


def is_sub_agent_tool(tool_name: str) -> bool:
    return _is_sub_agent_tool(tool_name)


def get_agent_active_form(arguments: str) -> str:
    """Return active form text for Agent tool based on its arguments."""
    from klaude_code.protocol.sub_agent import get_sub_agent_profile

    _DEFAULT = "Tasking"

    try:
        parsed = json.loads(arguments)
    except json.JSONDecodeError:
        return _DEFAULT

    if not isinstance(parsed, dict):
        return _DEFAULT

    args = cast(dict[str, Any], parsed)

    type_raw = args.get("type")
    if not isinstance(type_raw, str):
        return _DEFAULT

    try:
        profile = get_sub_agent_profile(type_raw.strip())
    except KeyError:
        return _DEFAULT
    return profile.active_form or _DEFAULT


def render_path(path: str, style: str, is_directory: bool = False) -> Text:
    display = shorten_path(path)
    if not display.startswith(("/", ".", "~")):
        display = "./" + display
    if is_directory:
        display = display.rstrip("/") + "/"
    text = Text(display, style=style, overflow="fold")
    if not path or os.getenv("KLAUDE_HYPERLINKS", "").strip().lower() in {"0", "off", "false"}:
        return text

    try:
        target = Path(path).expanduser()
        if not target.is_absolute():
            target = active_work_dir() / target
        uri = target.resolve().as_uri()
    except (OSError, RuntimeError, ValueError):
        return text

    # Keep the theme name for Rich to resolve when rendering.
    text.stylize(Style(link=uri))
    return text


def render_tool_call_tree(
    *,
    mark: str,
    tool_name: str,
    details: RenderableType | None,
    overflow: Literal["fold", "crop", "ellipsis", "ignore"] = "ellipsis",
    mark_style: StyleType = ThemeKey.TOOL_MARK,
) -> RenderableType:
    name = Text(tool_name, style=ThemeKey.TOOL_NAME, overflow=overflow)
    split = name.cell_len > TOOL_NAME_COLUMN_WIDTH
    heading: RenderableType = name
    if details is not None and not split:
        grid = create_grid(overflow=overflow, label_min_width=TOOL_NAME_COLUMN_WIDTH)
        grid.add_row(name, details)
        heading = grid
    row = Padding(
        TreeQuote.for_tool_call(
            heading,
            mark=mark,
            style=ThemeKey.TOOL_RESULT_TREE_PREFIX,
            style_first=mark_style,
        ),
        (0, 0, 0, TOOL_GROUP_INDENT),
        expand=False,
    )
    if not split or details is None or (isinstance(details, Text) and not details):
        return row
    if isinstance(details, Text) and details.overflow is None:
        details = details.copy()
        details.overflow = overflow
    return Group(row, AdaptiveIndent(details, TOOL_SUBJECT_INDENT))


def _format_structured_key(key: object) -> str:
    text = str(key)
    needs_quotes = (
        not text
        or text != text.strip()
        or ":" in text
        or any(ord(ch) < 32 or ord(ch) == 127 or ch in "\u2028\u2029" for ch in text)
    )
    return json.dumps(text, ensure_ascii=False) if needs_quotes else text


def _structured_tool_arguments(payload: dict[str, object] | list[object]) -> Text:
    lines: list[str] = []

    def append(value: object, *, indent: int, label: str = "") -> None:
        prefix = " " * indent
        if isinstance(value, (dict, list)) and value:
            if label:
                lines.append(f"{prefix}{label}")
                indent += INDENT_STEP
            if isinstance(value, dict):
                for key, item in cast(dict[str, object], value).items():
                    append(item, indent=indent, label=f"{_format_structured_key(key)}:")
            else:
                for item in cast(list[object], value):
                    append(item, indent=indent, label="-")
        else:
            separator = " " if label else ""
            lines.append(f"{prefix}{label}{separator}{json.dumps(value, ensure_ascii=False)}")

    append(payload, indent=0)
    return Text("\n".join(lines), style=ThemeKey.TOOL_PARAM, overflow="fold")


def render_generic_tool_call(
    tool_name: str, arguments: str, markup: str = MARK_GENERIC, *, detail: Detail = Detail.COMPACT
) -> RenderableType:
    if not arguments:
        return render_tool_call_tree(mark=markup, tool_name=tool_name, details=None)

    details: RenderableType
    try:
        payload = json.loads(arguments)
    except json.JSONDecodeError:
        details = Text(
            arguments.strip()[:INVALID_TOOL_CALL_MAX_LENGTH],
            style=ThemeKey.INVALID_TOOL_CALL_ARGS,
        )
    else:
        if detail is Detail.FULL and isinstance(payload, (dict, list)):
            details = _structured_tool_arguments(cast(dict[str, object] | list[object], payload))
        elif isinstance(payload, dict):
            payload_dict = cast(dict[str, Any], payload)
            if len(payload_dict) == 0:
                details = Text("", ThemeKey.TOOL_PARAM)
            elif len(payload_dict) == 1:
                details = Text(str(next(iter(payload_dict.values()))), ThemeKey.TOOL_PARAM)
            else:
                details = Text(
                    ", ".join([f"{k}: {v}" for k, v in payload_dict.items()]),
                    ThemeKey.TOOL_PARAM,
                )
        else:
            details = Text(str(payload)[:INVALID_TOOL_CALL_MAX_LENGTH], style=ThemeKey.INVALID_TOOL_CALL_ARGS)

    return render_tool_call_tree(
        mark=markup, tool_name=tool_name, details=details, overflow="ellipsis" if detail.is_compact else "fold"
    )


def tool_result_style(status: ToolResultStatus, *, success_style: str = ThemeKey.TOOL_RESULT) -> str:
    if status == "aborted":
        return ThemeKey.INTERRUPT
    if status == "error":
        return ThemeKey.ERROR
    return success_style


def render_generic_tool_result(
    result: str,
    *,
    status: ToolResultStatus = "success",
    detail: Detail = Detail.COMPACT,
    max_lines: int = FULL_TOOL_RESULT_MAX_LINES,
) -> RenderableType:
    """Render a generic tool result at the requested transcript detail."""
    style = tool_result_style(status)
    if not detail.is_compact:
        return truncate_middle_lines(result, max_lines=max_lines, base_style=style)

    text = truncate_middle(result, base_style=style)
    # Tool results should not reflow/wrap; use ellipsis when exceeding terminal width.
    text.no_wrap = True
    text.overflow = "ellipsis"
    return text


def render_fallback_tool_result(
    tool_name: str,
    result: str,
    *,
    status: ToolResultStatus = "success",
    detail: Detail = Detail.COMPACT,
    max_lines: int = FULL_TOOL_RESULT_MAX_LINES,
) -> RenderableType:
    if detail is Detail.FULL and status == "success" and tool_name not in {tools.BASH, tools.MANAGE_SHELL}:
        return truncate_head_lines(result, max_lines=max_lines, base_style=ThemeKey.TOOL_RESULT)
    return render_generic_tool_result(result, status=status, detail=detail, max_lines=max_lines)


# Upper bound on result panels, so they read as one consistent column instead
# of each box sizing itself to its longest line.
# Include the panel's borders and horizontal padding around diff content.
RESULT_PANEL_MAX_WIDTH = DIFF_MAX_RENDER_WIDTH + 4


def render_result_rail(
    content: RenderableType,
    *,
    indent: int = TOOL_SUBJECT_INDENT,
    style: StyleType = ThemeKey.LINES,
) -> RenderableType:
    """Attach a light left rail (`│ `) aligned so text stays on the subject column."""
    rail_indent = max(0, indent - 2)
    return AdaptiveIndent(Quote(content, prefix="│ ", style=style), rail_indent)


def render_result_panel(
    content: RenderableType,
    *,
    title: Text | None = None,
    indent: int = TOOL_RESULT_INDENT,
    border_style: str = ThemeKey.LINES,
) -> RenderableType:
    """The one box used for every block-level tool result (diffs, docs, search)."""
    # Constrain, not fix: the panel still shrinks to short content, but one long
    # line (a deep path, say) can no longer stretch it across the whole terminal
    # and leave the rest of the box looking empty.
    return Padding(
        Constrain(
            Panel(
                content,
                title=title,
                title_align="left",
                box=box.ROUNDED,
                border_style=border_style,
                expand=False,
            ),
            RESULT_PANEL_MAX_WIDTH,
        ),
        (0, 0, 0, indent),
        expand=False,
    )
