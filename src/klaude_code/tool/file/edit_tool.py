from __future__ import annotations

import asyncio
import difflib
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
    run_shielded_in_thread,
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


def _find_exact_spans(file_content: str, search_string: str) -> list[tuple[int, int]]:
    if not search_string:
        return []
    spans: list[tuple[int, int]] = []
    pos = 0
    step = len(search_string)
    while True:
        idx = file_content.find(search_string, pos)
        if idx == -1:
            break
        spans.append((idx, idx + step))
        pos = idx + step
    return spans


def _find_trailing_ws_spans(
    file_content: str,
    search_string: str,
    *,
    normalize_unicode: bool = False,
) -> list[tuple[int, int]]:
    """Return all non-overlapping non-empty spans matching search_string ignoring trailing horizontal whitespace."""
    if not search_string:
        return []
    search_lines = search_string.split("\n")
    ends_with_nl = search_string.endswith("\n")
    raw_search = search_lines[:-1] if ends_with_nl else search_lines
    if normalize_unicode:
        compare_search = [normalize_unicode_punctuation(line.rstrip(" \t")) for line in raw_search]
    else:
        compare_search = [line.rstrip(" \t") for line in raw_search]
    if not compare_search:
        return []

    file_lines = file_content.splitlines(keepends=True)
    n = len(compare_search)
    if n > len(file_lines):
        return []
    if normalize_unicode:
        file_stripped = [normalize_unicode_punctuation(line.rstrip("\r\n").rstrip(" \t")) for line in file_lines]
    else:
        file_stripped = [line.rstrip("\r\n").rstrip(" \t") for line in file_lines]

    offsets: list[int] = []
    cursor = 0
    for line in file_lines:
        offsets.append(cursor)
        cursor += len(line)

    spans: list[tuple[int, int]] = []
    i = 0
    limit = len(file_lines) - n + 1
    while i < limit:
        if file_stripped[i : i + n] == compare_search:
            start = offsets[i]
            matched = "".join(file_lines[i : i + n])
            if not ends_with_nl and matched.endswith("\n"):
                matched = matched[:-1]
            # Never allow fuzzy matching to produce a zero-length span (e.g. "\t" matching an empty line).
            if matched:
                spans.append((start, start + len(matched)))
                i += n
                continue
        i += 1
    return spans


def _find_match_spans(file_content: str, search_string: str) -> list[tuple[int, int]]:
    """Find all non-overlapping non-empty spans at the strictest matching level."""
    if not search_string:
        return []

    # Level 1: exact
    spans = _find_exact_spans(file_content, search_string)
    if spans:
        return spans

    # Level 2: trailing horizontal whitespace tolerant
    spans = _find_trailing_ws_spans(file_content, search_string, normalize_unicode=False)
    if spans:
        return spans

    # Level 3: Unicode punctuation / special space tolerant (1-to-1 codepoint map preserves indices)
    normalized_search = normalize_unicode_punctuation(search_string)
    normalized_file = normalize_unicode_punctuation(file_content)
    spans = _find_exact_spans(normalized_file, normalized_search)
    if spans:
        return spans

    # Level 4: trailing whitespace + Unicode punctuation tolerant
    return _find_trailing_ws_spans(file_content, search_string, normalize_unicode=True)


def _find_actual_string(file_content: str, search_string: str) -> str | None:
    spans = _find_match_spans(file_content, search_string)
    if not spans:
        return None
    start, end = spans[0]
    return file_content[start:end]


def _preserve_unchanged_context_lines(
    search_string: str,
    matched_slice: str,
    new_string: str,
) -> str:
    """When fuzzy-matched, copy unchanged context lines verbatim from the file slice."""
    if search_string == matched_slice:
        return new_string
    old_lines = search_string.split("\n")
    matched_lines = matched_slice.split("\n")
    new_lines = new_string.split("\n")
    if len(old_lines) != len(matched_lines):
        return new_string

    norm_old = [normalize_unicode_punctuation(line.rstrip(" \t")) for line in old_lines]
    norm_new = [normalize_unicode_punctuation(line.rstrip(" \t")) for line in new_lines]
    matcher = difflib.SequenceMatcher(a=norm_old, b=norm_new, autojunk=False)
    out: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            out.extend(matched_lines[i1:i2])
        else:
            out.extend(new_lines[j1:j2])
    return "\n".join(out)


_MAX_HINT_QUERY_LINES = 24
_MAX_HINT_SCAN_LINES = 4000


def _build_edit_miss_hint(content: str, old_string: str, new_string: str, *, max_lines: int = 12) -> str:
    """Build a concise, bounded recovery hint when old_string is not found."""
    if new_string and new_string in content:
        return "\nHint: new_string already appears in the file; this edit may already be applied."

    raw_query_lines = [line.strip() for line in old_string.splitlines() if line.strip()]
    if not raw_query_lines:
        return ""
    if len(raw_query_lines) > _MAX_HINT_QUERY_LINES:
        half = _MAX_HINT_QUERY_LINES // 2
        query_lines = raw_query_lines[:half] + raw_query_lines[-half:]
    else:
        query_lines = raw_query_lines
    file_lines = content.splitlines()
    if not file_lines:
        return ""

    query_tokens = [set(re.findall(r"[A-Za-z0-9_]+", q)) for q in query_lines]
    best_score = 0.0
    best_idx: int | None = None
    scan_limit = min(len(file_lines), _MAX_HINT_SCAN_LINES)
    for idx in range(scan_limit):
        stripped = file_lines[idx].strip()
        if not stripped:
            continue
        line_best = 0.0
        line_tokens = set(re.findall(r"[A-Za-z0-9_]+", stripped))
        for q, q_tok in zip(query_lines, query_tokens, strict=True):
            if stripped == q:
                line_best = 3.0
                break
            elif q in stripped or stripped in q:
                line_best = max(line_best, 2.0)
            elif q_tok and line_tokens:
                overlap = len(q_tok & line_tokens) / max(len(q_tok), len(line_tokens))
                if overlap >= 0.4:
                    line_best = max(line_best, overlap)
        if line_best > best_score:
            best_score = line_best
            best_idx = idx

    if best_idx is None:
        return ""

    window_half = max_lines // 2
    start = max(0, best_idx - window_half)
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
        if old_string == "":
            return (
                "<tool_use_error>old_string must not be empty for Edit. "
                "To create or overwrite a file, use the Write tool instead.</tool_use_error>"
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
            raise ValueError("old_string must not be empty for Edit")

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

        # Strip trailing whitespace from new_string (except for markdown files)
        old_string = normalize_newlines(args.old_string)
        is_markdown = file_path.lower().endswith((".md", ".mdx"))
        raw_new_string = normalize_newlines(args.new_string)
        if not is_markdown:
            raw_new_string = _strip_trailing_whitespace(raw_new_string)

        if old_string == raw_new_string:
            return message.ToolResultMessage(
                status="error",
                output_text=(
                    "<tool_use_error>No changes to make: old_string and new_string are exactly the same.</tool_use_error>"
                ),
            )

        # Find all non-empty spans at the strictest matching level.
        spans = _find_match_spans(before, old_string)
        if not spans:
            hint = await asyncio.to_thread(_build_edit_miss_hint, before, old_string, raw_new_string)
            return message.ToolResultMessage(
                status="error",
                output_text=f"<tool_use_error>String to replace not found in file.\nString: {old_string}{hint}</tool_use_error>",
            )
        if not args.replace_all and len(spans) > 1:
            return message.ToolResultMessage(
                status="error",
                output_text=(
                    f"<tool_use_error>Found {len(spans)} matches of the string to replace, but replace_all is false. "
                    "To replace all occurrences, set replace_all to true. To replace only one occurrence, "
                    f"please provide more context to uniquely identify the instance.\nString: {old_string}</tool_use_error>"
                ),
            )

        if len(spans) == 1 and not args.replace_all:
            start, end = spans[0]
            actual_old_string = before[start:end]
            replacement = _preserve_quote_style(old_string, actual_old_string, raw_new_string)
            replacement = _preserve_unchanged_context_lines(old_string, actual_old_string, replacement)
            if actual_old_string == replacement:
                return message.ToolResultMessage(
                    status="error",
                    output_text=(
                        "<tool_use_error>No changes to make: old_string and new_string are exactly the same.</tool_use_error>"
                    ),
                )
            # Smart deletion of trailing newline for single-line non-replace_all deletions.
            if replacement == "" and "\n" not in actual_old_string and end < len(before) and before[end] == "\n":
                after = before[:start] + before[end + 1 :]
            else:
                after = before[:start] + replacement + before[end:]
        else:
            # replace_all: replace every matched span from back to front so offsets stay exact.
            after = before
            for start, end in reversed(spans):
                actual_slice = before[start:end]
                replacement = _preserve_quote_style(old_string, actual_slice, raw_new_string)
                replacement = _preserve_unchanged_context_lines(old_string, actual_slice, replacement)
                after = after[:start] + replacement + after[end:]

        # If nothing changed due to replacement semantics, guard anyway
        if before == after:
            return message.ToolResultMessage(
                status="error",
                output_text=(
                    "<tool_use_error>No changes to make: old_string and new_string are exactly the same.</tool_use_error>"
                ),
            )

        try:
            _, cancelled = await run_shielded_in_thread(lambda: original.format.write(file_path, after))
        except (OSError, UnicodeError) as e:  # pragma: no cover
            return message.ToolResultMessage(status="error", output_text=f"<tool_use_error>{e}</tool_use_error>")

        track_file_access(file_tracker, file_path, content_sha256=original.format.hash_content(after))
        if cancelled:
            raise asyncio.CancelledError

        ui_extra = build_structured_diff(before, after, file_path=file_path)
        if context.file_change_summary is not None:
            context.file_change_summary.record_edited(file_path)
            context.file_change_summary.add_diff(
                added=ui_extra.files[0].stats_add,
                removed=ui_extra.files[0].stats_remove,
                path=file_path,
            )

        # Build output message
        if args.replace_all:
            msg = f"The file {file_path} has been updated. All occurrences were successfully replaced."
        else:
            msg = f"The file {file_path} has been updated successfully."
        return message.ToolResultMessage(status="success", output_text=msg, ui_extra=ui_extra)
