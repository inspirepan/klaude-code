from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path

from pydantic import BaseModel, Field

from klaude_code.protocol import llm_param, message, tools
from klaude_code.tool.core.abc import (
    ToolABC,
    ToolConcurrencyPolicy,
    ToolMetadata,
    format_validation_error,
    load_desc,
    register,
)
from klaude_code.tool.core.context import ToolContext
from klaude_code.tool.file.diff_builder import build_structured_diff
from klaude_code.tool.file.fs import (
    load_and_verify_tracked_file,
    normalize_newlines,
    normalize_unicode_punctuation,
    track_file_access,
    with_file_mutation_lock,
)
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


def _find_trailing_ws_match(file_content: str, search_string: str, *, normalize_unicode: bool = False) -> str | None:
    """Match search_string ignoring trailing horizontal whitespace on each line, returning the exact file slice."""
    search_lines = search_string.split("\n")
    if not search_lines:
        return None
    ends_with_nl = search_string.endswith("\n")
    raw_search = search_lines[:-1] if ends_with_nl else search_lines
    if normalize_unicode:
        compare_search = [normalize_unicode_punctuation(line.rstrip(" \t")) for line in raw_search]
    else:
        compare_search = [line.rstrip(" \t") for line in raw_search]
    if not compare_search:
        return None

    file_lines = file_content.splitlines(keepends=True)
    n = len(compare_search)
    if n > len(file_lines):
        return None
    if normalize_unicode:
        file_stripped = [normalize_unicode_punctuation(line.rstrip("\r\n").rstrip(" \t")) for line in file_lines]
    else:
        file_stripped = [line.rstrip("\r\n").rstrip(" \t") for line in file_lines]
    for i in range(len(file_lines) - n + 1):
        if file_stripped[i : i + n] == compare_search:
            matched = "".join(file_lines[i : i + n])
            if not ends_with_nl and matched.endswith("\n"):
                matched = matched[:-1]
            if matched in file_content:
                return matched
    return None


def _find_actual_string(file_content: str, search_string: str) -> str | None:
    if search_string in file_content:
        return search_string

    ws_match = _find_trailing_ws_match(file_content, search_string)
    if ws_match is not None:
        return ws_match

    normalized_search = normalize_unicode_punctuation(search_string)
    normalized_file = normalize_unicode_punctuation(file_content)
    idx = normalized_file.find(normalized_search)
    if idx != -1:
        return file_content[idx : idx + len(search_string)]

    return _find_trailing_ws_match(file_content, search_string, normalize_unicode=True)


def _build_edit_miss_hint(content: str, old_string: str, new_string: str, *, max_lines: int = 12) -> str:
    """Build a concise recovery hint when old_string is not found."""
    if new_string and new_string in content:
        return "\nHint: new_string already appears in the file; this edit may already be applied."

    query_lines = [line.strip() for line in old_string.splitlines() if line.strip()]
    if not query_lines:
        return ""
    file_lines = content.splitlines()
    if not file_lines:
        return ""

    query_tokens = [set(re.findall(r"[A-Za-z0-9_]+", q)) for q in query_lines]
    scores: list[tuple[float, int]] = []
    for idx, raw_line in enumerate(file_lines):
        stripped = raw_line.strip()
        if not stripped:
            continue
        best = 0.0
        line_tokens = set(re.findall(r"[A-Za-z0-9_]+", stripped))
        for q, q_tok in zip(query_lines, query_tokens, strict=True):
            if stripped == q:
                best = max(best, 3.0)
            elif q in stripped or stripped in q:
                best = max(best, 2.0)
            elif q_tok and line_tokens:
                overlap = len(q_tok & line_tokens) / max(len(q_tok), len(line_tokens))
                if overlap >= 0.4:
                    best = max(best, overlap)
        if best > 0.0:
            scores.append((best, idx))

    if not scores:
        return ""

    # Pick window centered on the highest-scoring anchor line
    scores.sort(key=lambda item: (-item[0], item[1]))
    anchor = scores[0][1]
    window_half = max_lines // 2
    start = max(0, anchor - window_half)
    end = min(len(file_lines), start + max_lines)
    start = max(0, end - max_lines)
    snippet = "\n".join(f"{line_no:>6}→{file_lines[line_no - 1]}" for line_no in range(start + 1, end + 1))
    return f"\nClosest lines in file:\n{snippet}"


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
    def metadata(cls) -> ToolMetadata:
        return ToolMetadata(concurrency_policy=ToolConcurrencyPolicy.CONCURRENT_WRITE)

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
            hint = _build_edit_miss_hint(content, old_string, new_string)
            return f"<tool_use_error>String to replace not found in file.\nString: {old_string}{hint}</tool_use_error>"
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
            return message.ToolResultMessage(status="error", output_text=format_validation_error(e))

        file_path = str(resolve_workspace_path(args.file_path, context.work_dir))

        async with with_file_mutation_lock(file_path):
            return await cls._call_locked(args, file_path, context)

    @classmethod
    async def _call_locked(cls, args: EditArguments, file_path: str, context: ToolContext) -> message.ToolResultMessage:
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
