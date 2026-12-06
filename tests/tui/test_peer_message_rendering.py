import pytest
from rich.console import Console

from klaude_code.protocol import events
from klaude_code.protocol.peer import PeerMessage
from klaude_code.tui.components.background_tasks import TaskDirectory, render_message, render_peer_message
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme
from klaude_code.tui.transcript_detail import Detail


def _incoming(body: str) -> events.UserMessageEvent:
    return events.UserMessageEvent(
        session_id="main",
        content=body,
        source="peer_message",
        peer_message=PeerMessage(
            id="message-1",
            sender_label="Alice",
            sender_session_id="sender",
            recipient="main",
            body=body,
            reply_to="prior-message",
        ),
    )


def test_full_incoming_peer_diagnostics_keep_quote_prefix_and_background() -> None:
    console = Console(width=100, theme=get_theme().app_theme)
    message = render_peer_message(_incoming("body"), detail=Detail.FULL, directory=TaskDirectory())
    rows = console.render_lines(message, pad=False)
    expected_background = console.get_style(ThemeKey.PEER_MESSAGE_BACKGROUND).bgcolor
    assert ["".join(seg.text for seg in row).rstrip() for row in rows] == [
        "  │ Alice · Received",
        "  │ body",
        "  │ sender: sender · recipient: main",
        "  │ id: message-1 · reply_to: prior-message",
    ]
    for row in rows:
        content = [seg for seg in row if seg.text.strip()]
        assert all(seg.style and seg.style.bgcolor == expected_background for seg in content)


@pytest.mark.parametrize("direction", ["from", "to"])
def test_compact_peer_hint_only_appears_when_body_exceeds_two_screen_rows(direction) -> None:
    body = ("x" * 55) + " tail"

    def paint(width: int, detail: Detail) -> list[str]:
        console = Console(width=width, theme=get_theme().app_theme)
        text = render_message(direction, "Alice", body, detail=detail)
        with console.capture() as captured:
            console.print(text)
        return [line.rstrip() for line in captured.get().splitlines()]

    clipped = paint(28, Detail.COMPACT)
    assert len(clipped) == 4
    assert clipped[2].endswith("…")
    assert clipped[3].lstrip() == "│ ctrl-o to expand"
    assert "tail" not in "\n".join(clipped)
    two_rows = paint(40, Detail.COMPACT)
    assert len(two_rows) == 3
    assert "tail" in "\n".join(two_rows)
    assert all("ctrl-o to expand" not in line for line in two_rows)
    expanded = "\n".join(paint(28, Detail.FULL))
    assert "tail" in expanded and "ctrl-o to expand" not in expanded
