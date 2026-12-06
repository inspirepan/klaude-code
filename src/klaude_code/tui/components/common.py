from collections.abc import Callable
from pathlib import Path
from typing import Literal

from rich.style import Style
from rich.table import Table
from rich.text import Text

from klaude_code.const import (
    MIN_HIDDEN_LINES_FOR_INDICATOR,
    TAB_EXPAND_WIDTH,
    TRUNCATE_DISPLAY_MAX_LINE_LENGTH,
    TRUNCATE_DISPLAY_MAX_LINES,
    TRUNCATE_HEAD_MAX_LINES,
)
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.workspace import active_work_dir


def format_pascal_case(name: str) -> str:
    """Convert kebab-case or snake_case name to PascalCase (e.g. 'general-purpose' -> 'GeneralPurpose')."""
    import re

    return "".join(word.capitalize() for word in re.split(r"[-_]", name))


def format_model_with_effort(model: str | None, effort: str | None) -> str:
    if not model:
        return ""
    selector = model.split("@", 1)[0]
    if not effort or effort in selector.split(":")[1:]:
        return model
    return f"{model} {effort}"


def shorten_path(path: str, *, relative_to_workspace: bool = True) -> str:
    """Shorten an absolute path against the session workspace or home directory."""

    path_obj = Path(path)
    if path_obj.is_absolute():
        if relative_to_workspace:
            try:
                relative = path_obj.relative_to(active_work_dir())
                return str(relative) if relative.parts else "."
            except ValueError:
                pass
        try:
            return str(Path("~") / path_obj.relative_to(Path.home()))
        except ValueError:
            pass
    return path


def format_elapsed_compact(seconds: float) -> str:
    """Format seconds into a compact human-readable duration string (e.g. 11s, 1m02s, 3h32m05s)."""
    total_seconds = max(0, int(seconds))
    if total_seconds < 60:
        return f"{total_seconds}s"

    minutes, sec = divmod(total_seconds, 60)
    if minutes < 60:
        return f"{minutes}m{sec:02d}s"

    hours, minute = divmod(minutes, 60)
    return f"{hours}h{minute:02d}m{sec:02d}s"


def format_number(tokens: int) -> str:
    if tokens < 1000:
        return f"{tokens}"
    if tokens < 1000000:
        k = tokens / 1000
        if k == int(k):
            return f"{int(k)}k"
        return f"{k:.1f}k"

    m = tokens // 1000000
    remaining = (tokens % 1000000) // 1000
    if remaining == 0:
        return f"{m}M"
    return f"{m}M{remaining}k"


def format_compact_token_values(
    *,
    input_tokens: int,
    cached_tokens: int,
    cache_write_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
) -> dict[str, str]:
    """Format split token counts using the compact status-bar notation."""
    values = {"in": f"↑{format_number(input_tokens)}"}
    if cached_tokens > 0:
        values["cache"] = f"◎{format_number(cached_tokens)}"
    if cache_write_tokens > 0:
        values["cache_write"] = f"⊕{format_number(cache_write_tokens)}"
    values["out"] = f"↓{format_number(output_tokens)}"
    if reasoning_tokens > 0:
        values["thought"] = f"∵{format_number(reasoning_tokens)}"
    return values


def format_compact_count(count: int) -> str:
    """Format a UI count with an uppercase thousands suffix."""
    return format_number(count).replace("k", "K")


def create_grid(
    *,
    overflow: Literal["fold", "crop", "ellipsis", "ignore"] = "fold",
    label_min_width: int = 0,
) -> Table:
    """Two-column grid. `label_min_width` pads the label column so the second column aligns."""
    grid = Table.grid(padding=(0, 1))
    grid.add_column(no_wrap=True, min_width=label_min_width or None)
    grid.add_column(overflow=overflow)
    return grid


def format_more_lines_indicator(hidden_lines: int, *, indent: int = 0) -> str:
    return f"{' ' * max(0, indent)}… (more {hidden_lines} lines)"


def format_preview_omission(hidden_lines: int) -> str:
    label = "line" if hidden_lines == 1 else "lines"
    return f"… ({hidden_lines} more {label})"


def truncate_head_lines(
    text: str,
    *,
    max_lines: int,
    base_style: str | Style | None = None,
) -> Text:
    """Keep the leading source lines and let Rich wrap them to the current width."""
    lines = text.splitlines()
    out = Text(style=base_style or "", overflow="fold")
    visible = lines[: max(0, max_lines)]
    out.append("\n".join(visible))
    if len(lines) > len(visible):
        if visible:
            out.append("\n")
        out.append(format_preview_omission(len(lines) - len(visible)), style=ThemeKey.TOOL_RESULT_TRUNCATED)
    return out


def truncate_middle_lines(
    text: str,
    *,
    max_lines: int,
    base_style: str | Style | None = None,
    format_omission: Callable[[int], str] = format_more_lines_indicator,
) -> Text:
    """Keep source formatting while limiting output to equally split head and tail lines."""
    style = base_style if base_style is not None else ""
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return Text(text, style=style, overflow="fold")

    limit = max(0, max_lines)
    head_count = limit // 2
    tail_count = limit - head_count
    out = Text(style=style, overflow="fold")
    if head_count:
        out.append("\n".join(lines[:head_count]) + "\n")
    out.append(format_omission(len(lines) - limit), style=ThemeKey.TOOL_RESULT_TRUNCATED)
    if tail_count:
        out.append("\n" + "\n".join(lines[-tail_count:]), style=style)
    return out


def _split_trimmed_lines(text: str) -> list[str]:
    lines = text.expandtabs(TAB_EXPAND_WIDTH).split("\n")
    start, end = 0, len(lines)
    while start < end and not lines[start].strip():
        start += 1
    while end > start and not lines[end - 1].strip():
        end -= 1
    return lines[start:end]


def truncate_middle(
    text: str,
    max_lines: int = TRUNCATE_DISPLAY_MAX_LINES,
    max_line_length: int = TRUNCATE_DISPLAY_MAX_LINE_LENGTH,
    *,
    base_style: str | Style | None = None,
    more_lines_indent: int = 0,
) -> Text:
    """Truncate long text for terminal display.

    Applies `ThemeKey.TOOL_RESULT_TRUNCATED` style to truncation indicators.
    """
    if max_lines <= 0:
        truncated_lines = text.split("\n")
        remaining = max(0, len(truncated_lines))
        return Text(
            format_more_lines_indicator(remaining, indent=more_lines_indent), style=ThemeKey.TOOL_RESULT_TRUNCATED
        )

    lines = _split_trimmed_lines(text)
    truncated_lines = 0
    head_lines: list[str] = []
    tail_lines: list[str] = []

    if len(lines) > max_lines:
        truncated_lines = len(lines) - max_lines

        # If the hidden section is too small, show everything instead of inserting
        # the "(more N lines)" indicator.
        if truncated_lines < MIN_HIDDEN_LINES_FOR_INDICATOR:
            truncated_lines = 0
            head_lines = lines
        else:
            head_count = max_lines // 2
            tail_count = max_lines - head_count
            head_lines = lines[:head_count]
            tail_lines = lines[-tail_count:]
    else:
        head_lines = lines

    def append_line(out: Text, line: str) -> None:
        if len(line) > max_line_length:
            extra_chars = len(line) - max_line_length
            out.append(line[:max_line_length])
            out.append_text(
                Text(
                    f" … (more {extra_chars} characters in this line)",
                    style=ThemeKey.TOOL_RESULT_TRUNCATED,
                )
            )
        else:
            out.append(line)

    out = Text()
    if base_style is not None:
        out.style = base_style

    for idx, line in enumerate(head_lines):
        append_line(out, line)
        if idx < len(head_lines) - 1 or truncated_lines > 0 or tail_lines:
            out.append("\n")

    if truncated_lines > 0:
        out.append_text(
            Text(
                f"{format_more_lines_indicator(truncated_lines, indent=more_lines_indent)}\n",
                style=ThemeKey.TOOL_RESULT_TRUNCATED,
            )
        )

    for idx, line in enumerate(tail_lines):
        append_line(out, line)
        if idx < len(tail_lines) - 1:
            out.append("\n")

    return out


def truncate_head(
    text: str,
    max_lines: int = TRUNCATE_HEAD_MAX_LINES,
    max_line_length: int = TRUNCATE_DISPLAY_MAX_LINE_LENGTH,
    *,
    base_style: str | Style | None = None,
    truncated_style: str | Style | None = None,
    more_lines_indent: int = 0,
) -> Text:
    """Truncate text to show only the first N lines."""
    lines = _split_trimmed_lines(text)

    out = Text(overflow="fold")
    if base_style is not None:
        out.style = base_style

    if len(lines) <= max_lines:
        for idx, line in enumerate(lines):
            if len(line) > max_line_length:
                out.append(line[:max_line_length])
                out.append_text(
                    Text(
                        f" … (more {len(line) - max_line_length} characters)",
                        style=truncated_style or ThemeKey.TOOL_RESULT_TRUNCATED,
                    )
                )
            else:
                out.append(line)
            if idx < len(lines) - 1:
                out.append("\n")
        return out

    for idx in range(max_lines):
        line = lines[idx]
        if len(line) > max_line_length:
            out.append(line[:max_line_length])
            out.append_text(
                Text(
                    f" … (more {len(line) - max_line_length} characters)",
                    style=truncated_style or ThemeKey.TOOL_RESULT_TRUNCATED,
                )
            )
        else:
            out.append(line)
        out.append("\n")

    remaining = len(lines) - max_lines
    out.append_text(
        Text(
            format_more_lines_indicator(remaining, indent=more_lines_indent),
            style=truncated_style or ThemeKey.TOOL_RESULT_TRUNCATED,
        )
    )

    return out
