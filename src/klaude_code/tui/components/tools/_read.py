import json
import re
from pathlib import Path
from typing import Any, cast

from rich.console import Group, RenderableType
from rich.text import Text

from klaude_code.const import DIFF_PREFIX_WIDTH, INVALID_TOOL_CALL_MAX_LENGTH, TAB_EXPAND_WIDTH
from klaude_code.prompts.messages import FILE_UNCHANGED_STUB
from klaude_code.protocol import tools
from klaude_code.protocol.models import ReadPreviewLine, ReadPreviewUIExtra
from klaude_code.tui.components.common import create_grid, format_preview_omission
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.components.tools._common import MARK_READ, render_path, render_tool_call_tree
from klaude_code.tui.components.tools._presentation import get_tool_display_name
from klaude_code.tui.transcript_detail import Detail

_NUMBERED_LINE = re.compile(r"^ *([0-9]+)→(.*)$")
_FILE_WRAPPER = re.compile(r"<(file|file_content)(?:\s[^>]*)?>\r?\n?(.*?)\r?\n?</\1>", re.DOTALL)
_SYSTEM_REMINDER = re.compile(r"(^|\n)<system-reminder>(.*?)</system-reminder>\s*$", re.DOTALL)
_PAGE_FOOTER = re.compile(r"… \((.*file has [0-9]+ lines total[^)]*), next_offset=([0-9]+|None)\)")
_SIZE_FOOTER = "... (content truncated due to size limit)"


def render_read_tool_call(arguments: str) -> RenderableType:
    tool_name = get_tool_display_name(tools.READ, arguments)
    details = Text("", ThemeKey.TOOL_PARAM)

    try:
        payload_raw: Any = json.loads(arguments)
    except json.JSONDecodeError:
        details = Text(
            arguments.strip()[:INVALID_TOOL_CALL_MAX_LENGTH],
            style=ThemeKey.INVALID_TOOL_CALL_ARGS,
        )

        return render_tool_call_tree(mark=MARK_READ, tool_name=tool_name, details=details, overflow="fold")

    if not isinstance(payload_raw, dict):
        details = Text(str(payload_raw)[:INVALID_TOOL_CALL_MAX_LENGTH], style=ThemeKey.INVALID_TOOL_CALL_ARGS)
        return render_tool_call_tree(mark=MARK_READ, tool_name=tool_name, details=details, overflow="fold")

    payload = cast(dict[str, Any], payload_raw)
    file_path = payload.get("file_path")
    limit = payload.get("limit", None)
    offset = payload.get("offset", None)
    offset_int = offset if isinstance(offset, int) and not isinstance(offset, bool) else None
    limit_int = limit if isinstance(limit, int) and not isinstance(limit, bool) else None

    if isinstance(file_path, str) and file_path:
        path_obj = Path(file_path)
        is_skill = path_obj.name == "SKILL.md"
        if is_skill:
            path_text = render_path(file_path, ThemeKey.TOOL_PARAM_FILE_PATH)
            skill_file = "SKILL.md"
            skill_file_start = path_text.plain.rfind(skill_file)
            if skill_file_start != -1:
                skill_file_end = skill_file_start + len(skill_file)
                path_text.stylize(ThemeKey.TOOL_PARAM_FILE_PATH_SKILL_FILE, skill_file_start, skill_file_end)

                slash_index = skill_file_start - 1
                if slash_index >= 0 and path_text.plain[slash_index] == "/":
                    skill_name_start = path_text.plain.rfind("/", 0, slash_index) + 1
                    if skill_name_start < slash_index:
                        path_text.stylize(ThemeKey.TOOL_PARAM_FILE_PATH_SKILL_NAME, skill_name_start, slash_index)
            details.append_text(path_text)
        else:
            details.append_text(render_path(file_path, ThemeKey.TOOL_PARAM_FILE_PATH))
    else:
        details.append("(no file_path)", style=ThemeKey.TOOL_PARAM)

    if limit_int is not None and offset_int is not None:
        details = (
            details.append_text(Text(" "))
            .append_text(Text(str(offset_int), ThemeKey.TOOL_PARAM))
            .append_text(Text(":", ThemeKey.TOOL_PARAM))
            .append_text(Text(str(offset_int + limit_int - 1), ThemeKey.TOOL_PARAM))
        )
    elif limit_int is not None and offset is None:
        details = (
            details.append_text(Text(" "))
            .append_text(Text("1", ThemeKey.TOOL_PARAM))
            .append_text(Text(":", ThemeKey.TOOL_PARAM))
            .append_text(Text(str(limit_int), ThemeKey.TOOL_PARAM))
        )
    elif offset_int is not None and limit is None:
        details = (
            details.append_text(Text(" "))
            .append_text(Text(str(offset_int), ThemeKey.TOOL_PARAM))
            .append_text(Text(":", ThemeKey.TOOL_PARAM))
            .append_text(Text("-", ThemeKey.TOOL_PARAM))
        )
    elif offset is not None or limit is not None:
        invalid_parts: list[str] = []
        if offset is not None and (offset_int is None or limit is not None):
            invalid_parts.append(f"offset={offset}")
        if limit is not None and (limit_int is None or offset is not None):
            invalid_parts.append(f"limit={limit}")
        if invalid_parts:
            details.append_text(Text(f" ({', '.join(invalid_parts)})", ThemeKey.INVALID_TOOL_CALL_ARGS))

    return render_tool_call_tree(mark=MARK_READ, tool_name=tool_name, details=details, overflow="fold")


def render_read_preview(ui_extra: ReadPreviewUIExtra, *, detail: Detail = Detail.COMPACT) -> RenderableType:
    """Render read preview with line numbers aligned to diff style."""
    grid = create_grid(overflow="ellipsis" if detail.is_compact else "fold")
    grid.padding = (0, 0)
    number_width = max(DIFF_PREFIX_WIDTH, max((len(str(line.line_no)) for line in ui_extra.lines), default=0))

    for line in ui_extra.lines:
        prefix = f"{line.line_no:>{number_width}} "
        content = line.content.expandtabs(TAB_EXPAND_WIDTH)
        grid.add_row(Text(prefix, ThemeKey.METADATA_DIM), Text(content, ThemeKey.TOOL_RESULT))

    if ui_extra.remaining_lines <= 0:
        return grid

    remaining_text = Text(
        " " * (number_width - 1) + format_preview_omission(ui_extra.remaining_lines),
        ThemeKey.TOOL_RESULT_TRUNCATED,
        overflow="ellipsis" if detail.is_compact else "fold",
        no_wrap=detail.is_compact,
    )
    return Group(grid, remaining_text)


def render_full_read_result(
    result: str, *, preview: ReadPreviewUIExtra | None, max_lines: int
) -> RenderableType | None:
    """Use the captured result so replay never rereads the working file."""
    if result.startswith("[image] "):
        return None
    if result == FILE_UNCHANGED_STUB:
        return Text("File unchanged since last read.", style=ThemeKey.METADATA_DIM)

    notes: list[Text] = []
    if reminder := _SYSTEM_REMINDER.search(result):
        result = result[: reminder.start()]
        notes.append(Text(reminder[2], style=ThemeKey.METADATA_DIM, overflow="fold"))
    if wrapper := _FILE_WRAPPER.fullmatch(result.strip("\r\n")):
        result = wrapper[2]

    normalized = result.replace("\r\n", "\n")
    lines = normalized.split("\n") if normalized else []
    footer = _PAGE_FOOTER.fullmatch(lines[-1]) if lines else None
    if footer:
        lines.pop()
        summary = footer[1].removesuffix(", use offset/limit to read other parts")
        next_offset = footer[2]
        if next_offset != "None":
            note = f"Read tool: {summary} · continue with offset {next_offset}"
        else:
            note = f"Read tool: {summary}"
        notes.insert(0, Text(note, style=ThemeKey.METADATA_DIM))
    elif lines and lines[-1] == _SIZE_FOOTER:
        lines.pop()
        if lines and not lines[-1]:
            lines.pop()
        notes.insert(0, Text("Read tool: content truncated due to size limit", style=ThemeKey.METADATA_DIM))

    # Prefer the captured tool output in full mode so offset>1 reads use the full
    # expanded line budget; keep ReadPreviewUIExtra as a fallback for legacy records.
    if lines:
        visible: list[ReadPreviewLine] = []
        for index, line in enumerate(lines[: max(0, max_lines)], start=1):
            source = _NUMBERED_LINE.fullmatch(line)
            visible.append(
                ReadPreviewLine(line_no=int(source[1]), content=source[2])
                if source
                else ReadPreviewLine(line_no=index, content=line)
            )
        preview = ReadPreviewUIExtra(lines=visible, remaining_lines=len(lines) - len(visible))
    if preview is not None and (preview.lines or preview.remaining_lines):
        return Group(render_read_preview(preview, detail=Detail.FULL), *notes)
    return Group(*notes) if notes else Text("(empty file)", style=ThemeKey.METADATA_DIM)
