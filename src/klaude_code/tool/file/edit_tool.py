from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

from klaude_code.protocol import llm_param, message, tools
from klaude_code.tool.core.abc import ToolABC, load_desc
from klaude_code.tool.core.context import ToolContext
from klaude_code.tool.core.registry import register
from klaude_code.tool.file.diff_builder import build_structured_diff
from klaude_code.tool.file.fs import load_and_verify_tracked_file, normalize_newlines, track_file_access
from klaude_code.workspace import resolve_workspace_path

# -- Quote normalization utilities (curly quotes <-> straight quotes) --

_LEFT_SINGLE_CURLY = "\u2018"
_RIGHT_SINGLE_CURLY = "\u2019"
_LEFT_DOUBLE_CURLY = "\u201c"
_RIGHT_DOUBLE_CURLY = "\u201d"


def _normalize_quotes(s: str) -> str:
    return (
        s.replace(_LEFT_SINGLE_CURLY, "'")
        .replace(_RIGHT_SINGLE_CURLY, "'")
        .replace(_LEFT_DOUBLE_CURLY, '"')
        .replace(_RIGHT_DOUBLE_CURLY, '"')
    )


def _find_actual_string(file_content: str, search_string: str) -> str | None:
    if search_string in file_content:
        return search_string

    normalized_search = _normalize_quotes(search_string)
    normalized_file = _normalize_quotes(file_content)
    idx = normalized_file.find(normalized_search)
    if idx != -1:
        return file_content[idx : idx + len(search_string)]
    return None


def _is_opening_context(chars: list[str], index: int) -> bool:
    if index == 0:
        return True
    prev = chars[index - 1]
    return prev in {" ", "\t", "\n", "\r", "(", "[", "{", "\u2014", "\u2013"}


def _apply_curly_double_quotes(s: str) -> str:
    chars = list(s)
    result: list[str] = []
    for i, ch in enumerate(chars):
        if ch == '"':
            result.append(_LEFT_DOUBLE_CURLY if _is_opening_context(chars, i) else _RIGHT_DOUBLE_CURLY)
        else:
            result.append(ch)
    return "".join(result)


def _apply_curly_single_quotes(s: str) -> str:
    chars = list(s)
    result: list[str] = []
    letter_re = re.compile(r"\w", re.UNICODE)
    for i, ch in enumerate(chars):
        if ch == "'":
            prev = chars[i - 1] if i > 0 else ""
            nxt = chars[i + 1] if i < len(chars) - 1 else ""
            if letter_re.match(prev) and letter_re.match(nxt):
                result.append(_RIGHT_SINGLE_CURLY)
            else:
                result.append(_LEFT_SINGLE_CURLY if _is_opening_context(chars, i) else _RIGHT_SINGLE_CURLY)
        else:
            result.append(ch)
    return "".join(result)


def _preserve_quote_style(old_string: str, actual_old_string: str, new_string: str) -> str:
    if old_string == actual_old_string:
        return new_string

    has_double = _LEFT_DOUBLE_CURLY in actual_old_string or _RIGHT_DOUBLE_CURLY in actual_old_string
    has_single = _LEFT_SINGLE_CURLY in actual_old_string or _RIGHT_SINGLE_CURLY in actual_old_string

    if not has_double and not has_single:
        return new_string

    result = new_string
    if has_double:
        result = _apply_curly_double_quotes(result)
    if has_single:
        result = _apply_curly_single_quotes(result)
    return result


def _strip_trailing_whitespace(s: str) -> str:
    return "\n".join(line.rstrip() for line in s.split("\n"))


@register(tools.EDIT)
class EditTool(ToolABC):
    class EditArguments(BaseModel):
        file_path: str
        old_string: str
        new_string: str
        replace_all: bool = Field(default=False)

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name=tools.EDIT,
            type="function",
            description=load_desc(Path(__file__).parent / "edit_tool.md"),
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The absolute path to the file to modify",
                    },
                    "old_string": {
                        "type": "string",
                        "description": "The text to replace",
                    },
                    "new_string": {
                        "type": "string",
                        "description": "The text to replace it with (must be different from old_string)",
                    },
                    "replace_all": {
                        "type": "boolean",
                        "default": False,
                        "description": "Replace all occurrences of old_string (default false)",
                    },
                },
                "required": ["file_path", "old_string", "new_string"],
                "additionalProperties": False,
            },
        )

    @classmethod
    def valid(
        cls, *, content: str, old_string: str, new_string: str, replace_all: bool
    ) -> str | None:  # returns error message or None
        if old_string == new_string:
            return (
                "<tool_use_error>No changes to make: old_string and new_string are exactly the same.</tool_use_error>"
            )
        count = content.count(old_string)
        if count == 0:
            return f"<tool_use_error>String to replace not found in file.\nString: {old_string}</tool_use_error>"
        if not replace_all and count > 1:
            return (
                f"<tool_use_error>Found {count} matches of the string to replace, but replace_all is false. To replace all occurrences, set replace_all to true. To replace only one occurrence, please provide more context to uniquely identify the instance.\n"
                f"String: {old_string}</tool_use_error>"
            )
        return None

    @classmethod
    def execute(cls, *, content: str, old_string: str, new_string: str, replace_all: bool) -> str:
        if old_string == "":
            # Creating new file content
            return new_string

        # Smart deletion: when deleting a single occurrence (new_string is empty, not replace_all)
        # and old_string doesn't end with a newline, also remove the trailing newline to avoid
        # leaving blank lines. Only for single replacement to avoid miscount with replace_all.
        if not replace_all and new_string == "" and "\n" not in old_string and content.find(old_string + "\n") != -1:
            return content.replace(old_string + "\n", new_string, 1)

        if replace_all:
            return content.replace(old_string, new_string)
        # Replace one occurrence only (we already ensured uniqueness)
        return content.replace(old_string, new_string, 1)

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        try:
            args = EditTool.EditArguments.model_validate_json(arguments)
        except ValueError as e:  # pragma: no cover - defensive
            return message.ToolResultMessage(status="error", output_text=f"Invalid arguments: {e}")

        file_path = str(resolve_workspace_path(args.file_path, context.work_dir))

        # Common file errors
        if os.path.isdir(file_path):
            return message.ToolResultMessage(
                status="error",
                output_text="<tool_use_error>Illegal operation on a directory: edit</tool_use_error>",
            )

        if args.old_string == "":
            return message.ToolResultMessage(
                status="error",
                output_text=(
                    "<tool_use_error>old_string must not be empty for Edit. "
                    "To create or overwrite a file, use the Write tool instead.</tool_use_error>"
                ),
            )

        # FileTracker checks (only for editing existing files)
        file_tracker = context.file_tracker
        if not os.path.exists(file_path):
            return message.ToolResultMessage(
                status="error",
                output_text=("File does not exist. If you want to create a file, use the Write tool instead."),
            )

        loaded = await load_and_verify_tracked_file(file_tracker, file_path, action="edit")
        if isinstance(loaded, str):
            return message.ToolResultMessage(status="error", output_text=loaded)
        original = loaded
        before = original.content

        # Quote normalization: find actual string in file (handles curly quotes)
        old_string = normalize_newlines(args.old_string)
        actual_old_string = _find_actual_string(before, old_string)
        if actual_old_string is None:
            actual_old_string = old_string  # fall through to valid() which will report not-found

        # Strip trailing whitespace from new_string (except for markdown files)
        is_markdown = file_path.lower().endswith((".md", ".mdx"))
        new_string = normalize_newlines(args.new_string)
        if not is_markdown:
            new_string = _strip_trailing_whitespace(new_string)

        # Preserve curly quote style when old_string was matched via normalization
        new_string = _preserve_quote_style(old_string, actual_old_string, new_string)

        err = cls.valid(
            content=before,
            old_string=actual_old_string,
            new_string=new_string,
            replace_all=args.replace_all,
        )
        if err is not None:
            return message.ToolResultMessage(status="error", output_text=err)

        after = cls.execute(
            content=before,
            old_string=actual_old_string,
            new_string=new_string,
            replace_all=args.replace_all,
        )

        # If nothing changed due to replacement semantics (should not happen after valid), guard anyway
        if before == after:
            return message.ToolResultMessage(
                status="error",
                output_text=(
                    "<tool_use_error>No changes to make: old_string and new_string are exactly the same.</tool_use_error>"
                ),
            )

        try:
            await asyncio.to_thread(original.format.write, file_path, after)
        except (OSError, UnicodeError) as e:  # pragma: no cover
            return message.ToolResultMessage(status="error", output_text=f"<tool_use_error>{e}</tool_use_error>")

        ui_extra = build_structured_diff(before, after, file_path=file_path)
        if context.file_change_summary is not None:
            context.file_change_summary.record_edited(file_path)
            context.file_change_summary.add_diff(
                added=ui_extra.files[0].stats_add,
                removed=ui_extra.files[0].stats_remove,
                path=file_path,
            )

        track_file_access(file_tracker, file_path, content_sha256=original.format.hash_content(after))

        # Build output message
        if args.replace_all:
            msg = f"The file {file_path} has been updated. All occurrences were successfully replaced."
        else:
            msg = f"The file {file_path} has been updated successfully."
        return message.ToolResultMessage(status="success", output_text=msg, ui_extra=ui_extra)
