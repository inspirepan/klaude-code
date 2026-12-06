import re
from typing import Literal

from rich import box
from rich.console import Group, RenderableType
from rich.panel import Panel
from rich.style import Style
from rich.text import Text

from klaude_code.protocol.models import SubAgentState, TaskMetadata
from klaude_code.tui.components.common import (
    format_compact_count,
    format_elapsed_compact,
    format_model_with_effort,
    format_pascal_case,
)
from klaude_code.tui.components.rich.clip import MaxLines
from klaude_code.tui.components.rich.markdown import NoInsetMarkdown
from klaude_code.tui.components.rich.quote import TreeQuote
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.components.tools import FileChangeStat
from klaude_code.tui.components.tools._presentation import display_path

_MARKDOWN_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+")
_MARKDOWN_PREFIX_RE = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|>\s*)")
COMPACT_CONTINUATION_PREFIX = "↳ "
# Continuation lines align under the arrow instead of restating it.
COMPACT_CONTINUATION_INDENT = " " * len(COMPACT_CONTINUATION_PREFIX)
# A one-line summary ellipsised mid-sentence says very little; a few wrapped
# lines usually carry the whole conclusion.
COMPACT_RESULT_MAX_LINES = 3


def sub_agent_token_count(metadata: TaskMetadata | None) -> int | None:
    """Total tokens a child spent, normalized across providers (see the Usage notes in AGENTS.md)."""
    if metadata is None or metadata.usage is None:
        return None
    usage = metadata.usage
    input_tokens = max(usage.input_tokens, usage.cached_tokens + usage.cache_write_tokens)
    return input_tokens + usage.output_tokens


def extract_result_summary(result: str) -> str:
    """Strip Markdown syntax from a result, keeping its line structure.

    Blank lines are dropped, but real line breaks survive: the renderer shows a
    few lines now, so the author's own structure reads better than one run-on line.
    """

    cleaned: list[str] = []
    for raw_line in result.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        text = _MARKDOWN_PREFIX_RE.sub("", _MARKDOWN_HEADING_RE.sub("", line))
        text = re.sub(r"!?(?:\[([^]]+)\])\([^)]+\)", r"\1", text)
        text = re.sub(r"[*`~]+", "", text)
        # Underscores only delimit emphasis at word edges; inside snake_case names they are text.
        text = re.sub(r"(?<!\w)_+|_+(?!\w)", "", text)
        text = " ".join(text.split())
        if text:
            cleaned.append(text)
    return "\n".join(cleaned)


def format_compact_result_summary(result_summary: str) -> str:
    """Return a normalized result; an empty one renders no body line at all."""

    return result_summary.strip()


def render_compact_sub_agent_summary(
    *,
    title: str,
    description: str,
    status: str,
    model_id: str | None,
    effort: str | None,
    duration_s: float | None,
    tool_count: int,
    token_count: int | None,
    result_summary: str,
    color: Style,
    changes: RenderableType | None = None,
) -> RenderableType:
    """Render a compact sub-agent summary: identity and metrics, the result head, the files it changed."""

    identity_style = Style(color=color.color, bold=True)
    first = Text(no_wrap=True, overflow="ellipsis")
    first.append(title, style=identity_style)
    if description:
        first.append(f" {description}", style=Style(color=color.color, italic=True))
    if status == "success":
        first.append(" ")
        first.append("✓", style=ThemeKey.METADATA_GREEN)
    elif status == "error":
        first.append(" ")
        first.append("✗", style=ThemeKey.ERROR_BOLD)
    else:
        first.append(" cancelled", style=ThemeKey.INTERRUPT)

    metrics: list[str] = []
    if model := format_model_with_effort(model_id, effort):
        metrics.append(model)
    if duration_s is not None:
        metrics.append(format_elapsed_compact(duration_s))
    if tool_count:
        metrics.append(f"{tool_count} {'tool' if tool_count == 1 else 'tools'}")
    if token_count is not None:
        metrics.append(f"{format_compact_count(token_count)} tokens")
    if metrics:
        first.append(f" · {' · '.join(metrics)}", style=ThemeKey.METADATA_DIM)

    parts: list[RenderableType] = [first]
    if format_compact_result_summary(result_summary):
        parts.append(render_compact_result_body(result_summary, color=color))
    if changes is not None:
        parts.append(changes)
    return Group(*parts)


def render_sub_agent_changes(files: list[FileChangeStat]) -> RenderableType:
    """Render run totals followed by one line per changed file."""
    line = Text(COMPACT_CONTINUATION_INDENT, no_wrap=True, overflow="ellipsis")
    line.append("± ", style=ThemeKey.TOOL_MARK)
    line.append(f"{len(files)} {'file' if len(files) == 1 else 'files'}", style=ThemeKey.TOOL_NAME)
    added = sum(file.added for file in files)
    removed = sum(file.removed for file in files)
    if added:
        line.append(f"  +{added}", style=ThemeKey.DIFF_STATS_ADD)
    if removed:
        line.append(f"  -{removed}", style=ThemeKey.DIFF_STATS_REMOVE)
    rows = [line]
    for file in files:
        row = Text(COMPACT_CONTINUATION_INDENT + "  ", overflow="fold")
        row.append(display_path(file.path), style=ThemeKey.TOOL_PARAM_FILE_PATH)
        if file.added:
            row.append(f"  +{file.added}", style=ThemeKey.DIFF_STATS_ADD)
        if file.removed:
            row.append(f"  -{file.removed}", style=ThemeKey.DIFF_STATS_REMOVE)
        rows.append(row)
    return Group(*rows)


def render_compact_result_body(result_summary: str, *, color: Style) -> RenderableType:
    """Render a sub-agent result as a few wrapped lines hanging off the ↳ marker."""

    # One source line per rendered line: wrapping a long path would spend the
    # whole budget on one value instead of showing several points.
    body = Text(
        format_compact_result_summary(result_summary),
        style=ThemeKey.TOOL_RESULT,
        no_wrap=True,
        overflow="ellipsis",
    )
    return MaxLines(
        TreeQuote(
            body,
            prefix_first=COMPACT_CONTINUATION_PREFIX,
            prefix_middle=COMPACT_CONTINUATION_INDENT,
            prefix_last=COMPACT_CONTINUATION_INDENT,
            style=Style(color=color.color),
            style_first=Style(color=color.color),
        ),
        COMPACT_RESULT_MAX_LINES,
        ellipsis_style=ThemeKey.TOOL_RESULT_TRUNCATED,
    )


def render_sub_agent_call(
    e: SubAgentState,
    style: Style | None = None,
    *,
    code_theme: str = "monokai",
    effective_model: str | None = None,
    effective_effort: str | None = None,
    parent_label: str | None = None,
) -> RenderableType:
    """Render sub-agent tool call header and prompt body."""
    header = _render_sub_agent_identity(e, style, parent_label=parent_label)
    if e.model:
        header.append(
            f" [model override: {format_model_with_effort(e.model, effective_effort)}]",
            style=ThemeKey.STATUS_HINT,
        )
    elif effective_model:
        header.append(
            f" [model default: {format_model_with_effort(effective_model, effective_effort)}]",
            style=ThemeKey.STATUS_HINT,
        )
    if e.fork_context:
        header.append(" [fork]", style=ThemeKey.STATUS_HINT)

    prompt_content: RenderableType = NoInsetMarkdown(
        e.sub_agent_prompt, code_theme=code_theme, style=Style(color=style.color) if style else ""
    )
    elements: list[RenderableType] = [
        header,
        Panel(prompt_content, box=box.ROUNDED, border_style=ThemeKey.LINES),
    ]
    return Group(*elements)


def _render_sub_agent_identity(
    state: SubAgentState,
    color: Style | None,
    *,
    parent_label: str | None = None,
) -> Text:
    name_style = Style(color=color.color if color else None, bold=True, reverse=True)
    header = Text.assemble((f"{format_pascal_case(state.sub_agent_type)} ", name_style))
    description = " ".join(state.sub_agent_desc.split())
    if parent_label:
        description = f"{parent_label} › {description or format_pascal_case(state.sub_agent_type)}"
    if description:
        header.append(f" {description}", style=Style(color=color.color if color else None))
    return header


def render_sub_agent_response(content: str, *, code_theme: str, mark: str = "●") -> RenderableType:
    return TreeQuote.for_tool_call(
        NoInsetMarkdown(content, code_theme=code_theme),
        mark=mark,
        style=ThemeKey.TOOL_RESULT,
        style_first=ThemeKey.TOOL_RESULT,
    )


def render_sub_agent_result(
    state: SubAgentState,
    result: str,
    *,
    status: Literal["done", "error", "interrupted"],
    color: Style | None,
    code_theme: str,
    parent_label: str | None = None,
) -> RenderableType:
    header = _render_sub_agent_identity(state, color, parent_label=parent_label)
    status_style = {"done": ThemeKey.METADATA_GREEN, "error": ThemeKey.ERROR, "interrupted": ThemeKey.INTERRUPT}
    header.append(" · ", style=ThemeKey.METADATA_DIM)
    header.append(status, style=status_style[status])
    if not result.strip():
        return header
    return Group(header, render_sub_agent_response(result, code_theme=code_theme, mark=" "))
