from pathlib import Path

import pytest

from klaude_code.protocol import events, message
from klaude_code.session.session import Session


@pytest.mark.parametrize(
    ("stdout", "expected_exit_code", "expected_output", "cancelled"),
    [
        ("Command exited with code 42\n(no output)", 42, ["(no output)"], False),
        ("Command exited with code -15\nfirst\n\nsecond", -15, ["first\n\nsecond"], False),
        ("regular output\nCommand exited with code 7", None, ["regular output\nCommand exited with code 7"], False),
        ("(command cancelled)", None, [], True),
    ],
)
def test_replay_bash_restores_exit_code_and_keeps_only_command_output(
    tmp_path: Path, stdout: str, expected_exit_code: int | None, expected_output: list[str], cancelled: bool
) -> None:
    session = Session(work_dir=tmp_path)
    session.conversation_history = [
        message.UserMessage(
            source="bash_mode",
            parts=message.text_parts_from_str(f"<bash-input>exit 42</bash-input>\n<bash-stdout>{stdout}</bash-stdout>"),
        )
    ]

    replay = list(session.get_history_item())

    assert [
        event.content for event in replay if isinstance(event, events.BashCommandOutputDeltaEvent)
    ] == expected_output
    end_events = [event for event in replay if isinstance(event, events.BashCommandEndEvent)]
    assert len(end_events) == 1
    assert end_events[0].exit_code == expected_exit_code
    assert end_events[0].cancelled is cancelled
