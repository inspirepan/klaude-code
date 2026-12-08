import asyncio
import io
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Literal

from markdown_it import MarkdownIt
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.utils import get_cwidth
from rich.console import Console
from rich.syntax import Syntax
from rich.text import Text

from klaude_code.protocol import events, message
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.input.key_bindings import copy_to_clipboard
from klaude_code.tui.input.pt_theme import get_theme_name
from klaude_code.tui.terminal.selector import PreviewContent, SelectItem, select_one

from .command_abc import Agent, CommandABC, CommandResult
from .registry import inline_selector
from .types import CommandName

COPY_RESPONSE_LENGTH_THRESHOLD = 200
_MAX_PREVIEW_SOURCE_LINES = 200
_MAX_SYNTAX_HIGHLIGHT_CHARS = 8192
_MARKDOWN_PARSER = MarkdownIt("commonmark")


@dataclass(frozen=True, slots=True)
class _CodeBlock:
    lang: str
    code: str


@dataclass(frozen=True, slots=True)
class _CopyTarget:
    kind: Literal["code", "assistant", "btw"]
    text: str
    label: str
    history_index: int
    lang: str = ""
    block_index: int | None = None


class CopyCommand(CommandABC):
    """Copy a code block or response to the system clipboard."""

    @property
    def name(self) -> CommandName:
        return CommandName.COPY

    @property
    def summary(self) -> str:
        return "Select a code block or response to copy (/copy N, /copy code [N])"

    @property
    def is_interactive(self) -> bool:
        return True

    @property
    def supports_inline_selection(self) -> bool:
        return True

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "N | code [N]"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        arg = user_input.text.strip()
        select = inline_selector.get()
        if not arg:
            items = _build_copy_items(agent.session.conversation_history)
            if not items:
                return _command_output(
                    agent,
                    f"(no code block or response longer than {COPY_RESPONSE_LENGTH_THRESHOLD} characters to copy)",
                    is_error=True,
                )
            if select is None:
                selected = await asyncio.to_thread(_select_copy_entry_sync, items)
            else:
                selected = await select(
                    _copy_picker_heading(items),
                    items,
                    initial_value=items[0].value,
                    preview_renderer=_render_copy_preview,
                )
            if selected is None:
                return _command_output(agent, "(copy cancelled)")
            return await _copy_response(agent, selected.text, selected.label)

        parts = arg.split()
        if parts[0].lower() in {"code", "c"}:
            if len(parts) > 2:
                return _invalid_arg_output(agent, arg)
            if len(parts) == 1:
                n = 1
            else:
                n = _parse_positive_int(parts[1])
                if n is None:
                    return _invalid_arg_output(agent, arg)

            blocks = _collect_code_blocks(agent.session.conversation_history)
            if n > len(blocks):
                suffix = f" (only {len(blocks)} available)" if blocks else ""
                return _command_output(agent, f"(no code block to copy{suffix})", is_error=True)
            block = blocks[n - 1]
            return await _copy_response(agent, block.code, _code_block_copy_label(block.lang, n))

        if len(parts) != 1:
            return _invalid_arg_output(agent, arg)

        n = _parse_positive_int(parts[0])
        if n is None:
            return _invalid_arg_output(agent, arg)

        text = _collect_assistant_text(agent.session.conversation_history, n)
        if not text:
            suffix = f" (only {_count_assistant(agent.session.conversation_history)} available)"
            return _command_output(agent, f"(no assistant message to copy{suffix})", is_error=True)

        label = "last assistant message" if n == 1 else f"assistant message #{n} from the end"
        return await _copy_response(agent, text, label)


def _parse_positive_int(raw: str) -> int | None:
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 1 else None


def _invalid_arg_output(agent: Agent, arg: str) -> CommandResult:
    return _command_output(
        agent,
        f"Invalid /copy argument: {arg!r} (expected N, or 'code [N]').",
        is_error=True,
    )


def _code_block_copy_label(lang: str, n: int) -> str:
    lang_prefix = f"{lang} " if lang else ""
    if n == 1:
        return f"last {lang_prefix}code block"
    return f"{lang_prefix}code block #{n} from the end"


async def _copy_response(agent: Agent, text: str, label: str) -> CommandResult:
    if not await asyncio.to_thread(copy_to_clipboard, text):
        return _command_output(agent, "Could not copy to clipboard.", is_error=True)
    if inline_selector.get() is not None:
        return CommandResult(toast=f"Copied {label} ({len(text):,} chars)")
    return _command_output(agent, f"Copied {label} to clipboard.")


def _extract_code_blocks(text: str) -> list[_CodeBlock]:
    """Extract non-empty fenced code blocks from Markdown text in source order."""
    if "```" not in text and "~~~" not in text:
        return []
    try:
        tokens = _MARKDOWN_PARSER.parse(text)
    except Exception:
        return []
    blocks: list[_CodeBlock] = []
    for token in tokens:
        if token.type != "fence":
            continue
        code = token.content.rstrip("\n")
        if not code.strip():
            continue
        lang = (token.info or "").strip().partition(" ")[0]
        blocks.append(_CodeBlock(lang=lang, code=code))
    return blocks


def _collect_code_blocks(history: Sequence[message.HistoryEvent]) -> list[_CodeBlock]:
    """Collect unique fenced code blocks from newest to oldest across copyable history entries."""
    collected: list[_CodeBlock] = []
    seen_code: set[str] = set()
    for history_index in range(len(history) - 1, -1, -1):
        text = _format_copyable_entry(history[history_index])
        if not text:
            continue
        for block in reversed(_extract_code_blocks(text)):
            if block.code in seen_code:
                continue
            seen_code.add(block.code)
            collected.append(block)
    return collected


def _build_copy_items(history: Sequence[message.HistoryEvent]) -> list[SelectItem[_CopyTarget]]:
    targets: list[_CopyTarget] = []
    seen_code: set[str] = set()
    for history_index in range(len(history) - 1, -1, -1):
        entry = history[history_index]
        text = _format_copyable_entry(entry)
        if not text:
            continue
        is_btw = isinstance(entry, message.SideQuestionEntry)
        blocks = _extract_code_blocks(text)
        for block_index in range(len(blocks) - 1, -1, -1):
            block = blocks[block_index]
            if block.code in seen_code:
                continue
            seen_code.add(block.code)
            lang_prefix = f"{block.lang} " if block.lang else ""
            targets.append(
                _CopyTarget(
                    kind="code",
                    text=block.code,
                    label=f"selected {lang_prefix}code block",
                    history_index=history_index,
                    lang=block.lang,
                    block_index=block_index,
                )
            )
        if len(text) > COPY_RESPONSE_LENGTH_THRESHOLD:
            targets.append(
                _CopyTarget(
                    kind="btw" if is_btw else "assistant",
                    text=text,
                    label="selected btw answer" if is_btw else "selected assistant message",
                    history_index=history_index,
                )
            )

    if not targets:
        return []

    number_width = len(str(len(targets)))
    preview_width = max(20, min(100, shutil.get_terminal_size().columns - number_width - 8))
    continuation_indent = " " * (number_width + 2)
    items: list[SelectItem[_CopyTarget]] = []

    for position, target in enumerate(targets, 1):
        title = _build_target_title(
            position=position,
            number_width=number_width,
            preview_width=preview_width,
            continuation_indent=continuation_indent,
            target=target,
        )
        if target.kind == "code":
            search_text = f"code {target.lang} {target.text}".strip()
        elif target.kind == "btw":
            search_text = f"btw reply {target.text}"
        else:
            search_text = f"reply {target.text}"

        items.append(
            SelectItem(
                title=title,
                value=target,
                search_text=search_text,
            )
        )
    return items


def _build_target_title(
    *,
    position: int,
    number_width: int,
    preview_width: int,
    continuation_indent: str,
    target: _CopyTarget,
) -> list[tuple[str, str]]:
    if target.kind == "code":
        badge_label = target.lang or "code"
        badge_style = "class:accent.cyan"
        line_count = len(target.text.splitlines()) or 1
        line_word = "line" if line_count == 1 else "lines"
        badge_meta = f" · {line_count} {line_word}"
        content_style = "class:msg"
        snippet_source = next((line.strip() for line in target.text.splitlines() if line.strip()), "")
    elif target.kind == "btw":
        badge_label = "btw"
        badge_style = "class:accent.magenta"
        badge_meta = f" · {len(target.text):,} chars"
        content_style = "class:msg class:accent.magenta"
        snippet_source = " ".join(target.text.split())
    else:
        badge_label = "reply"
        badge_style = "class:accent.blue"
        badge_meta = f" · {len(target.text):,} chars"
        content_style = "class:msg"
        snippet_source = " ".join(target.text.split())

    snippet, _ = _truncate_cells(snippet_source, preview_width)
    title: list[tuple[str, str]] = [
        ("class:meta", f"{position:>{number_width}}. "),
        (badge_style, badge_label),
        ("class:meta", f"{badge_meta}\n"),
    ]
    if snippet:
        title.extend(
            [
                (content_style, continuation_indent),
                (content_style, f"{snippet}\n"),
            ]
        )
    title.append((content_style, "\n"))
    return title


def _render_copy_preview(target: _CopyTarget, width: int) -> PreviewContent:
    """Render syntax-highlighted preview content for the highlighted /copy item."""
    safe_width = max(width, 1)
    total_lines = len(target.text.splitlines()) or 1
    line_word = "line" if total_lines == 1 else "lines"
    meta = f" · {total_lines} {line_word} · {len(target.text):,} chars"

    if target.kind == "code":
        header = [("class:accent.cyan bold", target.lang or "code"), ("class:meta", meta)]
        lexer = target.lang or "text"
    elif target.kind == "btw":
        header = [("class:accent.magenta bold", "/btw"), ("class:meta", meta)]
        lexer = "markdown"
    else:
        header = [("class:accent.blue bold", "Reply"), ("class:meta", meta)]
        lexer = "markdown"

    rendered_lines = _render_preview_lines(target.text, lexer, safe_width, get_theme_name())
    return PreviewContent(
        header=header,
        lines=[list(line) for line in rendered_lines],
    )


def _ansi_to_fragment_lines(ansi_text: str) -> list[tuple[tuple[str, str], ...]]:
    """Convert ANSI text to per-line coalesced prompt_toolkit style/text fragments."""
    cleaned = ansi_text.removesuffix("\n")
    raw_fragments = to_formatted_text(ANSI(cleaned))
    lines: list[list[tuple[str, str]]] = [[]]

    for item in raw_fragments:
        style, text = item[0], item[1]
        if text == "\n":
            lines.append([])
            continue
        if "\n" not in text:
            _append_coalesced(lines[-1], style, text)
            continue
        parts = text.split("\n")
        for idx, part in enumerate(parts):
            if part:
                _append_coalesced(lines[-1], style, part)
            if idx < len(parts) - 1:
                lines.append([])

    return [tuple(line) for line in lines]


def _append_coalesced(line: list[tuple[str, str]], style: str, text: str) -> None:
    if not text:
        return
    if line and line[-1][0] == style:
        line[-1] = (style, line[-1][1] + text)
    else:
        line.append((style, text))


def _text_line_to_fragments(line: Text) -> tuple[tuple[str, str], ...]:
    if not line.plain:
        return ()
    buf = io.StringIO()
    line_console = Console(file=buf, force_terminal=True, color_system="truecolor", width=max(line.cell_len + 1, 1))
    line_console.print(line, end="")
    lines = _ansi_to_fragment_lines(buf.getvalue())
    return lines[0] if lines else ()


@lru_cache(maxsize=64)
def _render_preview_lines(
    text: str,
    lexer: str,
    width: int,
    theme_name: str,
) -> tuple[tuple[tuple[str, str], ...], ...]:
    source_lines = text.splitlines()
    omitted_lines = 0
    if len(source_lines) > _MAX_PREVIEW_SOURCE_LINES:
        omitted_lines = len(source_lines) - _MAX_PREVIEW_SOURCE_LINES
        sample = "\n".join(source_lines[:_MAX_PREVIEW_SOURCE_LINES])
    else:
        sample = text

    code_theme = get_theme(theme_name).code_theme
    measure_console = Console(file=io.StringIO(), force_terminal=True, color_system="truecolor", width=width)
    rendered_lines: list[tuple[tuple[str, str], ...]] | None = None

    if lexer != "text" and len(sample) <= _MAX_SYNTAX_HIGHLIGHT_CHARS:
        try:
            highlighted = Syntax(sample, lexer, theme=code_theme, padding=(0, 0)).highlight(sample)
            if highlighted.plain.endswith("\n"):
                highlighted.right_crop(1)
            highlighted.no_wrap = False
            highlighted.overflow = "fold"
            wrapped_lines = highlighted.wrap(measure_console, width, overflow="fold")
            rendered_lines = [_text_line_to_fragments(line) for line in wrapped_lines]
        except Exception:
            rendered_lines = None

    if rendered_lines is None:
        plain = Text(sample)
        plain.expand_tabs(4)
        wrapped = plain.wrap(measure_console, width, overflow="fold")
        rendered_lines = [(("class:preview_content", line.plain),) if line.plain else () for line in wrapped]

    if omitted_lines > 0:
        rendered_lines.append((("class:meta", f"… ({omitted_lines} more lines not shown in preview)"),))

    return tuple(rendered_lines)


def _copy_picker_heading(items: list[SelectItem[_CopyTarget]]) -> str:
    has_code = any(item.value is not None and item.value.kind == "code" for item in items)
    has_response = any(item.value is not None and item.value.kind != "code" for item in items)
    if has_code and has_response:
        return f"Select to copy ({len(items)}):"
    if has_code:
        return f"Select a code block to copy ({len(items)}):"
    return f"Select a response to copy ({len(items)}):"


def _select_copy_entry_sync(items: list[SelectItem[_CopyTarget]]) -> _CopyTarget | None:
    try:
        return select_one(
            message=_copy_picker_heading(items),
            items=items,
            pointer="→",
            initial_value=items[0].value,
            preview_renderer=_render_copy_preview,
        )
    except KeyboardInterrupt:
        return None


def _format_copyable_entry(entry: message.HistoryEvent) -> str:
    if isinstance(entry, message.AssistantMessage):
        return _format_assistant(entry)
    if isinstance(entry, message.SideQuestionEntry):
        return entry.answer.strip()
    return ""


def _truncate_cells(text: str, width: int) -> tuple[str, bool]:
    if width <= 0:
        return "", bool(text)
    if get_cwidth(text) <= width:
        return text, False
    ellipsis = "…"
    ellipsis_width = get_cwidth(ellipsis)
    if width <= ellipsis_width:
        return ellipsis[:width], True
    trimmed, _ = _split_at_cells(text, width - ellipsis_width)
    return trimmed.rstrip() + ellipsis, True


def _preview_lines(text: str, width: int) -> tuple[str, str]:
    single_line = " ".join(text.split())
    first_line, remaining = _split_at_cells(single_line, width)
    second_line, overflow = _split_at_cells(remaining, width)
    if overflow:
        second_line, _ = _split_at_cells(remaining, width - get_cwidth("…"))
        second_line = second_line.rstrip() + "…"
    return first_line, second_line


def _split_at_cells(text: str, width: int) -> tuple[str, str]:
    used = 0
    for index, char in enumerate(text):
        char_width = get_cwidth(char)
        if used + char_width > width:
            return text[:index].rstrip(), text[index:].lstrip()
        used += char_width
    return text, ""


def _collect_assistant_text(history: list[message.HistoryEvent], n: int) -> str:
    """Collect the Nth-latest assistant response (n=1 is the most recent)."""
    seen = 0
    for i in range(len(history) - 1, -1, -1):
        msg = history[i]
        if isinstance(msg, message.AssistantMessage):
            seen += 1
            if seen == n:
                return _format_assistant(msg)
    return ""


def _count_assistant(history: list[message.HistoryEvent]) -> int:
    return sum(1 for m in history if isinstance(m, message.AssistantMessage))


def _format_assistant(msg: message.AssistantMessage) -> str:
    return message.join_text_parts(msg.parts).strip()


def _command_output(agent: Agent, content: str, *, is_error: bool = False) -> CommandResult:
    return CommandResult(
        events=[
            events.NoticeEvent(
                session_id=agent.session.id,
                content=content,
                is_error=is_error,
            )
        ],
    )
