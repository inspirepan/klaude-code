import re

from rich.console import RenderableType

from klaude_code.tui.components.rich.markdown import ThinkingMarkdown
from klaude_code.tui.components.rich.quote import TreeQuote
from klaude_code.tui.components.rich.theme import ThemeKey

THINKING_MARK = "∵"


def normalize_thinking_content(content: str) -> str:
    """Normalize thinking content for display."""
    text = content.rstrip()

    # Weird case of Gemini 3
    text = text.replace("\\n\\n\n\n", "")

    # Fix OpenRouter OpenAI reasoning formatting where segments like
    # "text**Title**\n\n" lose the blank line between segments.
    # We want: "text\n**Title**\n" so that each bold title starts on
    # its own line and uses a single trailing newline.
    text = re.sub(r"([^\n])(\*\*[^*]+?\*\*)\n\n", r"\1  \n\n\2  \n", text)

    # Remove extra newlines between back-to-back bold titles, eg
    # "**Title1****Title2**" -> "**Title1**\n\n**Title2**".
    text = text.replace("****", "**\n\n**")

    # Compact double-newline after bold so the body text follows
    # directly after the title line, using a markdown line break.
    text = text.replace("**\n\n", "**  \n")

    return text


def render_sub_agent_thinking(content: str, *, code_theme: str) -> RenderableType:
    """Render a completed sub-agent thinking block."""
    body = ThinkingMarkdown(
        normalize_thinking_content(content),
        code_theme=code_theme,
        style=ThemeKey.THINKING,
    )
    return TreeQuote.for_tool_call(body, mark=THINKING_MARK, style=ThemeKey.THINKING, style_first=ThemeKey.THINKING)
