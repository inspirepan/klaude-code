from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from klaude_code.protocol import message
from klaude_code.session.session import Session
from klaude_code.tui.command import copy_cmd

pytestmark = pytest.mark.usefixtures("isolated_home")


class _DummyAgent:
    def __init__(self, session: Session):
        self.session = session
        self.profile = None


def arun(coro: Any) -> Any:
    return asyncio.run(coro)


def test_copy_command_selects_assistant_message(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    first_answer = "first answer " * 20
    second_answer = "second answer " * 20
    session.conversation_history = [
        message.UserMessage(parts=message.text_parts_from_str("hi")),
        message.AssistantMessage(parts=message.text_parts_from_str(first_answer)),
        message.AssistantMessage(parts=message.text_parts_from_str(second_answer)),
    ]

    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)
    monkeypatch.setattr(copy_cmd, "_select_copy_entry_sync", lambda items: items[1].value)

    cmd = copy_cmd.CopyCommand()
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="")))

    assert copied == [first_answer.strip()]


def test_copy_command_includes_btw_answers_in_selector(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    side_answer = "side answer " * 30
    main_answer = "main answer " * 30
    session.conversation_history = [
        message.AssistantMessage(parts=message.text_parts_from_str(main_answer)),
        message.SideQuestionEntry(question="side question", answer=side_answer),
    ]
    copied: list[str] = []
    selected_items: list[copy_cmd.SelectItem[Any]] = []

    def _select(items: list[copy_cmd.SelectItem[Any]]) -> Any:
        selected_items.extend(items)
        return items[0].value

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)
    monkeypatch.setattr(copy_cmd, "_select_copy_entry_sync", _select)

    result = arun(copy_cmd.CopyCommand().run(_DummyAgent(session), message.UserInputPayload(text="")))

    assert copied == [side_answer.strip()]
    targets = [item.value for item in selected_items if item.value is not None]
    assert [t.history_index for t in targets] == [1, 0]
    assert [t.kind for t in targets] == ["btw", "assistant"]
    preview = "".join(text for _, text in selected_items[0].title)
    assert preview.count("\n") == 3
    assert "btw" in preview
    assert "side answer" in preview
    assert selected_items[0].title[1] == ("class:accent.magenta", "btw")
    assert selected_items[1].title[1] == ("class:accent.blue", "reply")
    assert "reply" in selected_items[1].search_text
    assert "btw" in selected_items[0].search_text
    assert result.events is not None
    assert result.events[0].content == "Copied selected btw answer to clipboard."


def test_copy_preview_uses_two_terminal_width_aware_lines() -> None:
    first, second = copy_cmd._preview_lines("甲" * 25, width=20)

    assert first == "甲" * 10
    assert second == "甲" * 9 + "…"


def test_copy_selector_only_includes_responses_longer_than_threshold() -> None:
    history = [
        message.AssistantMessage(parts=message.text_parts_from_str("a" * 200)),
        message.AssistantMessage(parts=message.text_parts_from_str("b" * 201)),
    ]

    items = copy_cmd._build_copy_items(history)

    assert [item.value.history_index for item in items if item.value is not None] == [1]


def test_copy_selector_includes_short_code_blocks_without_length_threshold(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    bash_code = "cd /private/tmp && trash \\\n  dir-a \\\n  dir-b"
    short_reply = f"Run this:\n```bash\n{bash_code}\n```"
    assert len(short_reply) <= copy_cmd.COPY_RESPONSE_LENGTH_THRESHOLD
    session.conversation_history = [
        message.AssistantMessage(parts=message.text_parts_from_str(short_reply)),
    ]
    copied: list[str] = []
    seen_items: list[copy_cmd.SelectItem[Any]] = []

    def _select(items: list[copy_cmd.SelectItem[Any]]) -> Any:
        seen_items.extend(items)
        return items[0].value

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)
    monkeypatch.setattr(copy_cmd, "_select_copy_entry_sync", _select)

    result = arun(copy_cmd.CopyCommand().run(_DummyAgent(session), message.UserInputPayload(text="")))

    assert len(seen_items) == 1
    assert seen_items[0].value is not None
    assert seen_items[0].value.kind == "code"
    assert seen_items[0].value.lang == "bash"
    assert copy_cmd._copy_picker_heading(seen_items) == "Select a code block to copy (1):"
    assert "bash" in seen_items[0].search_text
    assert "code" in seen_items[0].search_text
    assert "trash" in seen_items[0].search_text
    preview = "".join(text for _, text in seen_items[0].title)
    assert "bash" in preview
    assert "3 lines" in preview
    assert copied == [bash_code]
    assert result.events is not None
    assert result.events[0].content == "Copied selected bash code block to clipboard."


def test_copy_selector_orders_code_blocks_and_long_responses_newest_first() -> None:
    long_reply = (
        "Intro " * 40 + "\n```bash\necho first\n```\n" + '\n```python title="demo.py"\ndef f():\n    return 1\n```\n'
    )
    history = [
        message.AssistantMessage(parts=message.text_parts_from_str("```sh\nls -la\n```")),
        message.AssistantMessage(parts=message.text_parts_from_str(long_reply)),
    ]

    items = copy_cmd._build_copy_items(history)
    targets = [item.value for item in items if item.value is not None]

    assert [(t.kind, t.lang, t.history_index) for t in targets] == [
        ("code", "python", 1),
        ("code", "bash", 1),
        ("assistant", "", 1),
        ("code", "sh", 0),
    ]
    assert targets[0].text == "def f():\n    return 1"
    assert copy_cmd._copy_picker_heading(items) == "Select to copy (4):"


def test_copy_extracts_nested_and_indented_fences() -> None:
    text = (
        "- item\n"
        "  ```bash\n"
        "  echo in-list\n"
        "  ```\n\n"
        "> ```python\n"
        "> def g():\n"
        ">     return 2\n"
        "> ```\n\n"
        "`````markdown\n"
        "```go\n"
        "func hi() {}\n"
        "```\n"
        "`````\n\n"
        "~~~\n"
        "plain tilde\n"
        "~~~\n\n"
        "```bash\n"
        "   \n"
        "```\n"
    )

    blocks = copy_cmd._extract_code_blocks(text)

    assert [(b.lang, b.code) for b in blocks] == [
        ("bash", "echo in-list"),
        ("python", "def g():\n    return 2"),
        ("markdown", "```go\nfunc hi() {}\n```"),
        ("", "plain tilde"),
    ]


def test_copy_command_code_shortcut_and_nth_latest(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [
        message.AssistantMessage(parts=message.text_parts_from_str("```bash\necho one\n```")),
        message.SideQuestionEntry(question="btw", answer="```\nplain two\n```"),
        message.AssistantMessage(parts=message.text_parts_from_str("```python\nprint(3)\n```\n```sh\necho four\n```")),
    ]
    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)
    cmd = copy_cmd.CopyCommand()

    r1 = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="code")))
    r2 = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="c 2")))
    r3 = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="code 3")))
    r4 = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="c 4")))

    assert copied == ["echo four", "print(3)", "plain two", "echo one"]
    assert r1.events is not None and r1.events[0].content == "Copied last sh code block to clipboard."
    assert r2.events is not None and r2.events[0].content == "Copied python code block #2 from the end to clipboard."
    assert r3.events is not None and r3.events[0].content == "Copied code block #3 from the end to clipboard."
    assert r4.events is not None and r4.events[0].content == "Copied bash code block #4 from the end to clipboard."


def test_copy_command_code_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [
        message.AssistantMessage(parts=message.text_parts_from_str("plain text only")),
    ]
    copied: list[str] = []
    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", lambda text: copied.append(text) or True)
    cmd = copy_cmd.CopyCommand()

    no_code = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="code")))
    assert copied == []
    assert no_code.events is not None
    assert no_code.events[0].is_error is True
    assert "no code block" in no_code.events[0].content

    for bad_arg in ("code 0", "code abc", "code 1 2", "1 2"):
        bad = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text=bad_arg)))
        assert bad.events is not None and bad.events[0].is_error is True

    session.conversation_history.append(
        message.AssistantMessage(parts=message.text_parts_from_str("```bash\necho ok\n```"))
    )
    out_of_range = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="code 2")))
    assert out_of_range.events is not None
    assert out_of_range.events[0].is_error is True
    assert "only 1 available" in out_of_range.events[0].content


def test_copy_deduplicates_identical_code_blocks_keeping_newest(monkeypatch: pytest.MonkeyPatch) -> None:
    repeated = "cd /private/tmp && trash \\\n  dir-a \\\n  dir-b"
    earlier = "git status -sb"
    history: list[message.HistoryEvent] = [
        message.AssistantMessage(parts=message.text_parts_from_str(f"```bash\n{earlier}\n```")),
        message.AssistantMessage(parts=message.text_parts_from_str(f"```sh\n{repeated}\n```")),
        message.AssistantMessage(parts=message.text_parts_from_str(f"```bash\n{repeated}\n```")),
    ]

    items = copy_cmd._build_copy_items(history)
    targets = [item.value for item in items if item.value is not None]
    assert [(t.kind, t.lang, t.history_index, t.text) for t in targets] == [
        ("code", "bash", 2, repeated),
        ("code", "bash", 0, earlier),
    ]

    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = history
    copied: list[str] = []
    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", lambda text: copied.append(text) or True)
    cmd = copy_cmd.CopyCommand()
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="code 1")))
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="code 2")))
    assert copied == [repeated, earlier]


def test_render_copy_preview_highlights_code_wraps_cjk_and_caps_huge_content() -> None:
    from klaude_code.tui.components.rich import install_rich_cjk_wrap_patch

    install_rich_cjk_wrap_patch()

    code_target = copy_cmd._CopyTarget(
        kind="code",
        text="cd /private/tmp && trash \\\n  dir-a\n  dir-b",
        label="selected bash code block",
        history_index=0,
        lang="bash",
        block_index=0,
    )
    code_preview = copy_cmd._render_copy_preview(code_target, width=50)
    assert code_preview.header[0] == ("class:accent.cyan bold", "bash")
    assert "3 lines" in code_preview.header[1][1]
    rendered_code = "\n".join("".join(text for _s, text in line) for line in code_preview.lines)
    assert "cd /private/tmp && trash \\" in rendered_code
    assert "  dir-a" in rendered_code
    assert "  dir-b" in rendered_code

    cjk_text = "确认 4 个检出目录仍在，`release-20261208` 也保留着。当前会话只能对工作区内的路径执行 `trash`，所以还没移动这 4 个目录。"
    reply_target = copy_cmd._CopyTarget(
        kind="assistant",
        text=cjk_text,
        label="selected assistant message",
        history_index=1,
    )
    reply_preview = copy_cmd._render_copy_preview(reply_target, width=40)
    assert reply_preview.header[0] == ("class:accent.blue bold", "Reply")
    joined_cjk = "".join("".join(text for _s, text in line) for line in reply_preview.lines)
    assert "当前会话只能对工作区内的路径执行 `trash`" in joined_cjk

    huge_text = "\n".join(f"line {i}" for i in range(250))
    huge_target = copy_cmd._CopyTarget(
        kind="btw",
        text=huge_text,
        label="selected btw answer",
        history_index=2,
    )
    huge_preview = copy_cmd._render_copy_preview(huge_target, width=50)
    assert huge_preview.header[0] == ("class:accent.magenta bold", "/btw")
    last_line = "".join(text for _s, text in huge_preview.lines[-1])
    assert "50 more lines not shown in preview" in last_line


def test_copy_command_ignores_assistant_images_without_text(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [
        message.AssistantMessage(
            parts=[
                *message.text_parts_from_str(""),
                message.ImageFilePart(file_path="/tmp/foo.png"),
            ]
        )
    ]

    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)

    cmd = copy_cmd.CopyCommand()
    result = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="")))

    assert copied == []
    assert result.events is not None


def test_copy_command_uses_last_assistant_message(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [
        message.UserMessage(parts=message.text_parts_from_str("do stuff")),
        message.AssistantMessage(parts=message.text_parts_from_str("before")),
        message.ToolResultMessage(call_id="c0", tool_name="Bash", status="success", output_text="ok"),
        message.AssistantMessage(parts=message.text_parts_from_str("after")),
    ]

    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)

    cmd = copy_cmd.CopyCommand()
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="1")))

    assert copied == ["after"]


def test_copy_command_nth_latest(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [
        message.AssistantMessage(parts=message.text_parts_from_str("a1")),
        message.UserMessage(parts=message.text_parts_from_str("q")),
        message.AssistantMessage(parts=message.text_parts_from_str("a2")),
        message.AssistantMessage(parts=message.text_parts_from_str("a3")),
    ]

    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)

    cmd = copy_cmd.CopyCommand()
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="1")))
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="2")))
    _ = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="3")))

    assert copied == ["a3", "a2", "a1"]


def test_copy_command_invalid_n(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [message.AssistantMessage(parts=message.text_parts_from_str("a1"))]

    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)

    cmd = copy_cmd.CopyCommand()
    result = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="abc")))
    assert copied == []
    assert result.events is not None

    result = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="5")))
    assert copied == []
    assert result.events is not None


def test_copy_command_no_assistant_message(monkeypatch: pytest.MonkeyPatch) -> None:
    session = Session.create(work_dir=Path.cwd())
    session.conversation_history = [message.UserMessage(parts=message.text_parts_from_str("hi"))]

    copied: list[str] = []

    def _copy(text: str) -> bool:
        copied.append(text)
        return True

    monkeypatch.setattr(copy_cmd, "copy_to_clipboard", _copy)

    cmd = copy_cmd.CopyCommand()
    result = arun(cmd.run(_DummyAgent(session), message.UserInputPayload(text="")))

    assert copied == []
    assert result.events is not None
