from __future__ import annotations

import asyncio
from threading import Event

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from klaude_code.tui.terminal.modal import collect_modal, run_modal


@pytest.mark.parametrize("cancel_task", [False, True])
def test_modal_releases_input_on_remote_close_or_runner_cancel(cancel_task: bool) -> None:
    async def scenario() -> None:
        closed, started, released = Event(), Event(), Event()

        def collect() -> None:
            with create_pipe_input() as pipe:
                app: Application[None] = Application(input=pipe, output=DummyOutput())
                app.before_render += lambda _: started.set()
                try:
                    run_modal(app, closed)
                finally:
                    released.set()

        task = asyncio.create_task(collect_modal(collect, closed))
        assert await asyncio.to_thread(started.wait, 2)
        if cancel_task:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
        else:
            closed.set()
            await asyncio.wait_for(task, 2)
        assert released.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize("question_mode", [False, True])
def test_repl_and_external_picker_swap_in_one_terminal_frame(
    question_mode: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from collections.abc import Callable
    from io import StringIO
    from types import SimpleNamespace

    from prompt_toolkit.application.current import create_app_session
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput
    from klaude_code.tui.terminal import ask_user_question, selector
    from klaude_code.tui.terminal.ask_user_question import select_questions
    from klaude_code.tui.terminal.selector import QuestionPrompt, SelectItem, select_one

    monkeypatch.setenv("TERM", "xterm")
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(selector, "sys", SimpleNamespace(stdin=tty, stdout=tty))
    monkeypatch.setattr(ask_user_question, "sys", SimpleNamespace(stdin=tty, stdout=tty))

    async def scenario() -> None:
        stream = StringIO()
        output = Vt100_Output(stream, lambda: Size(rows=24, columns=80), term="xterm", enable_cpr=False)

        async def until(predicate: Callable[[], bool]) -> None:
            while not predicate():
                await asyncio.sleep(0.005)

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            prompt = PromptToolkitInput()
            repl = prompt._session.app
            painted = asyncio.Event()
            repl.after_render += lambda _: painted.set()
            prompt_task = asyncio.create_task(prompt._run_prompt())
            closed = Event()
            try:
                await asyncio.wait_for(painted.wait(), 1)
                prompt._session.default_buffer.insert_text("retained draft")
                await asyncio.wait_for(until(lambda: "retained draft" in stream.getvalue()), 1)
                stream.seek(0)
                stream.truncate()

                resume = await prompt.pause_for_external_input()
                assert "\x1b[J" not in stream.getvalue()
                item = SelectItem(title=[("", "Pick this item\n")], value="picked", search_text="pick")

                def collect() -> object:
                    if question_mode:
                        return select_questions(
                            questions=[
                                QuestionPrompt(header="Question", message="Pick one", items=[item], multi_select=False)
                            ],
                            closed=closed,
                        )
                    return select_one(message="Pick one", items=[item], closed=closed)

                picker = asyncio.create_task(collect_modal(collect, closed, return_to_prompt=True))
                try:
                    await asyncio.wait_for(until(lambda: "Pick this item" in stream.getvalue()), 2)
                    opened = stream.getvalue()
                    assert opened.count("\x1b[J") == 1
                    assert opened.count("\x1b[?2026h") == opened.count("\x1b[?2026l") == 1
                    assert opened.index("\x1b[?2026h") < opened.index("\x1b[J") < opened.index("Pick this item")
                finally:
                    closed.set()
                    await asyncio.wait_for(picker, 2)
                    painted.clear()
                    resume()
                await asyncio.wait_for(painted.wait(), 1)
                closed_frame = stream.getvalue()[len(opened) :]
                assert closed_frame.count("\x1b[J") == 1
                assert closed_frame.count("\x1b[?2026h") == closed_frame.count("\x1b[?2026l") == 1
                assert (
                    closed_frame.index("\x1b[?2026h")
                    < closed_frame.index("\x1b[J")
                    < closed_frame.index("retained draft")
                )
            finally:
                prompt_task.cancel()
                await asyncio.gather(prompt_task, return_exceptions=True)

    asyncio.run(scenario())
