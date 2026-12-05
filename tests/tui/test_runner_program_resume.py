import asyncio
import base64
import contextlib
import re
import signal
import sys
from collections.abc import Callable
from io import StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from klaude_code.app.session_lease import SessionLease
from klaude_code.protocol import op
from klaude_code.session import Session
from klaude_code.session.store_registry import get_store_for_path
from klaude_code.tui import runner
from klaude_code.tui.client import SessionInfoSnapshot
from klaude_code.tui.input.draft_store import SessionDraftStore
from klaude_code.tui.terminal import program_resume, selector
from tests.tui.test_runner_local import FakeDisplay, FakeRuntimeClient

_TOKEN = "test-program-resume-token"


class _Terminal(StringIO):
    def isatty(self) -> bool:
        return True

    def records(self) -> list[dict[str, str]]:
        return [
            dict(field.split("=", 1) for field in body.split(":"))
            for body in re.findall(r"\x1b\]7577;([^\x1b]+)\x1b\\", self.getvalue())
        ]

    def commands(self) -> list[list[str]]:
        return [
            [base64.b64decode(arg).decode() for arg in record["argv"].split(",")]
            for record in self.records()
            if "argv" in record
        ]


class _ResumeRuntime(FakeRuntimeClient):
    on_session_info: Callable[[SessionInfoSnapshot], None]

    def publish_session(self, *, has_user_messages: bool, work_dir: str = "/nonexistent-work-dir") -> None:
        self.on_session_info(
            SessionInfoSnapshot(session_id=self.session_id, work_dir=work_dir, has_user_messages=has_user_messages)
        )

    async def start(self) -> None:
        self.publish_session(has_user_messages=False)

    async def submit(self, operation: op.Operation) -> str:
        if isinstance(operation, op.RunAgentOperation):
            self.publish_session(has_user_messages=True)
        return await super().submit(operation)

    async def switch_session(self, session_id: str) -> None:
        await super().switch_session(session_id)
        self.publish_session(has_user_messages=False)


@pytest.fixture
def resume_tui(monkeypatch: pytest.MonkeyPatch) -> tuple[_ResumeRuntime, _Terminal]:
    client, terminal = _ResumeRuntime(), _Terminal()

    def build_client(_session_id: str, *, on_session_info: Callable[[SessionInfoSnapshot], None], **_kwargs: Any):
        client.on_session_info = on_session_info
        return client

    monkeypatch.setattr(sys, "__stdout__", terminal)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(runner, "LocalRuntimeClient", build_client)
    monkeypatch.setattr(runner, "TUIDisplay", FakeDisplay)
    monkeypatch.setattr(runner, "update_terminal_title", lambda: None)
    monkeypatch.setattr(runner, "load_config", lambda: SimpleNamespace(theme="dark"))
    monkeypatch.setattr(runner.ProgramStatusReporter, "from_terminal", classmethod(lambda cls: None))
    monkeypatch.setattr(runner.Session, "exists", staticmethod(lambda *a, **k: False))
    return client, terminal


async def _wait_until(check: Callable[[], bool]) -> None:
    async with asyncio.timeout(3):
        while not check():
            await asyncio.sleep(0.005)


def _start_tui() -> asyncio.Task[None]:
    return asyncio.create_task(runner.run_local("sess-1", resume_token=_TOKEN, resume_executable="klaude"))


@pytest.mark.parametrize("exit_key", ["/exit\r", "\x03\x03", "\x04"])
def test_user_exit_clears_program_resume(resume_tui: tuple[_ResumeRuntime, _Terminal], exit_key: str) -> None:
    client, terminal = resume_tui

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: bool(terminal.records()))
            pipe.send_text(exit_key)
            await asyncio.wait_for(task, 3)

    asyncio.run(run())
    assert client.closed
    assert terminal.commands() == [["klaude"]]
    assert base64.b64decode(terminal.records()[0]["cwd"]).decode() == "/nonexistent-work-dir"
    assert terminal.records()[-1]["clear"] == "1"


@pytest.mark.parametrize(("exit_normally", "fresh_start"), [(False, True), (True, False), (True, True)])
def test_runner_only_trashes_its_new_unused_sessions_after_normal_exit(
    resume_tui: tuple[_ResumeRuntime, _Terminal],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    exit_normally: bool,
    fresh_start: bool,
) -> None:
    client, terminal = resume_tui
    paths = get_store_for_path(tmp_path).paths
    for session_id in ("sess-1", "with-draft", "with-events", "empty", "busy"):
        Session.create(id=session_id, work_dir=tmp_path).ensure_meta_exists()
    SessionDraftStore(project=paths).save("with-draft", "unsent")
    paths.events_file("with-events").write_text("saved history\n")
    busy = SessionLease("busy")
    candidates = iter(("with-draft", "with-events", "empty", "busy"))
    trashed: list[str] = []

    async def create_session() -> str:
        return next(candidates)

    def trash(argv: list[str], **_kwargs: Any) -> None:
        assert client.closed
        directory = Path(argv[-1])
        assert SessionLease.is_active(directory.name)
        trashed.append(directory.name)
        directory.rename(tmp_path / f"trashed-{directory.name}")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(runner, "uuid4", lambda: SimpleNamespace(hex="sess-1"))
    monkeypatch.setattr(client, "create_session", create_session)
    monkeypatch.setattr(runner.shutil, "which", lambda name: f"/fake/{name}")
    monkeypatch.setattr(runner.subprocess, "run", trash)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = asyncio.create_task(
                runner.run_local(
                    None if fresh_start else "sess-1",
                    work_dir=tmp_path,
                    resume_token=_TOKEN,
                    resume_executable="klaude",
                )
            )
            await _wait_until(lambda: bool(terminal.records()))
            for session_id in ("with-draft", "with-events", "empty", "busy"):
                pipe.send_text("/new\r")
                await _wait_until(lambda session_id=session_id: client.session_id == session_id)
            if exit_normally:
                pipe.send_text("/exit\r")
            else:
                pipe.close()
            await asyncio.wait_for(task, 3)

    try:
        asyncio.run(run())
    finally:
        busy.close()
    expected = {"empty"} if exit_normally else set()
    if exit_normally and fresh_start:
        expected.add("sess-1")
    assert set(trashed) == expected
    assert paths.meta_file("sess-1").exists() == ("sess-1" not in expected)


@pytest.mark.parametrize("reset", ["new", "retract"])
def test_resume_target_tracks_session_switch_and_retraction(
    resume_tui: tuple[_ResumeRuntime, _Terminal], reset: str
) -> None:
    client, terminal = resume_tui

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: len(terminal.commands()) == 1)
            pipe.send_text("hello\r")
            await _wait_until(lambda: len(terminal.commands()) == 2)
            if reset == "new":
                pipe.send_text("/new\r")
            else:
                client.publish_session(has_user_messages=False)
            await _wait_until(lambda: len(terminal.commands()) == 3)
            pipe.send_text("/exit\r")
            await asyncio.wait_for(task, 3)

    asyncio.run(run())
    assert terminal.commands() == [["klaude"], ["klaude", "-r", "sess-1"], ["klaude"]]
    assert terminal.records()[-1]["clear"] == "1"


@pytest.mark.parametrize("confirm_after_cancel", [False, True])
def test_busy_exit_requires_confirmation_before_clearing(
    monkeypatch: pytest.MonkeyPatch,
    resume_tui: tuple[_ResumeRuntime, _Terminal],
    confirm_after_cancel: bool,
) -> None:
    client, terminal = resume_tui
    choices: list[bool] = []

    def select_exit(**_kwargs: object) -> bool:
        choice = bool(choices)
        choices.append(choice)
        return choice

    client.owned_tasks_running = True
    monkeypatch.setattr(runner, "select_one", select_exit)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: bool(terminal.records()))
            pipe.send_text("/exit\r")
            await _wait_until(lambda: choices == [False])
            pipe.send_text("still working\r")
            await _wait_until(lambda: bool(client.ops_of(op.RunAgentOperation)))
            assert not task.done()
            assert all("clear" not in record for record in terminal.records())
            if confirm_after_cancel:
                pipe.send_text("/exit\r")
            else:
                pipe.close()
            await asyncio.wait_for(task, 3)

    asyncio.run(run())
    assert choices == ([False, True] if confirm_after_cancel else [False])
    assert [record["clear"] for record in terminal.records() if "clear" in record] == (
        ["1"] if confirm_after_cancel else []
    )


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM])
def test_termination_preserves_resume_record(
    resume_tui: tuple[_ResumeRuntime, _Terminal], signum: signal.Signals
) -> None:
    client, terminal = resume_tui

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: bool(terminal.records()))
            signal.raise_signal(signum)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 3)

    # A regression in handler registration should fail the test instead of killing pytest.
    previous = signal.signal(signum, lambda *_: None)
    try:
        asyncio.run(run())
    finally:
        signal.signal(signum, previous)

    assert client.closed
    assert terminal.commands() == [["klaude"]]
    assert all("clear" not in record for record in terminal.records())


@pytest.mark.parametrize("disconnect", ["sigterm", "prompt-eof"])
def test_disconnect_suppresses_queued_clear_during_runtime_close(
    monkeypatch: pytest.MonkeyPatch, resume_tui: tuple[_ResumeRuntime, _Terminal], disconnect: str
) -> None:
    client, terminal = resume_tui

    async def run() -> None:
        closing, finish_close, blocked_write, retried_write = (asyncio.Event() for _ in range(4))
        writable = True
        close = client.close

        def can_write() -> bool:
            if not writable:
                blocked_write.set()
            elif closing.is_set():
                retried_write.set()
            return writable

        async def hold_close() -> None:
            closing.set()
            await finish_close.wait()
            await close()

        monkeypatch.setattr(program_resume, "stdout_writable", can_write)
        monkeypatch.setattr(client, "close", hold_close)

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: bool(terminal.records()))
            writable = False
            client.publish_session(has_user_messages=False, work_dir="/invalid\nwork-dir")
            await asyncio.wait_for(blocked_write.wait(), 3)
            if disconnect == "sigterm":
                signal.raise_signal(signal.SIGTERM)
            else:
                pipe.close()
            await asyncio.wait_for(closing.wait(), 3)
            writable = True
            try:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(retried_write.wait(), 0.25)
            finally:
                finish_close.set()
            if disconnect == "sigterm":
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 3)
            else:
                await asyncio.wait_for(task, 3)

    previous = signal.signal(signal.SIGTERM, lambda *_: None)
    try:
        asyncio.run(run())
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert client.closed
    assert all("clear" not in record for record in terminal.records())


@pytest.mark.parametrize("disconnect", ["sigterm", "modal-eof"])
def test_busy_exit_modal_releases_stdin_on_disconnect(
    monkeypatch: pytest.MonkeyPatch, resume_tui: tuple[_ResumeRuntime, _Terminal], disconnect: str
) -> None:
    client, terminal = resume_tui
    client.owned_tasks_running = True
    tty = SimpleNamespace(isatty=lambda: True)
    monkeypatch.setattr(selector, "sys", SimpleNamespace(stdin=tty, stdout=tty))
    opened, stopped = Event(), Event()
    run_modal = selector.run_modal

    def observe_modal(app: Application[bool | None], closed: Event | None = None) -> bool | None:
        app.after_render += lambda _: opened.set()
        try:
            return run_modal(app, closed)
        finally:
            stopped.set()

    monkeypatch.setattr(selector, "run_modal", observe_modal)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: bool(terminal.records()))
            pipe.send_text("/exit\r")
            await _wait_until(opened.is_set)
            if disconnect == "sigterm":
                try:
                    signal.raise_signal(signal.SIGTERM)
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 3)
                    assert stopped.is_set()
                finally:
                    pipe.close()
                    await _wait_until(stopped.is_set)
            else:
                pipe.close()
                await asyncio.wait_for(task, 3)
            assert stopped.is_set()

    previous = signal.signal(signal.SIGTERM, lambda *_: None)
    reporter = runner.ProgramResumeReporter
    try:
        with (
            patch.object(reporter, "suppress_writes", autospec=True, side_effect=reporter.suppress_writes) as suppress,
            patch.object(reporter, "close", autospec=True, side_effect=reporter.close) as close,
        ):
            asyncio.run(run())
            suppress.assert_called_once()
            close.assert_awaited_once_with(suppress.call_args.args[0], clear=False)
    finally:
        signal.signal(signal.SIGTERM, previous)

    assert client.closed
    assert all("clear" not in record for record in terminal.records())


def test_resume_target_waits_for_session_work_dir(
    monkeypatch: pytest.MonkeyPatch, resume_tui: tuple[_ResumeRuntime, _Terminal]
) -> None:
    client, terminal = resume_tui

    async def start() -> None:
        client.publish_session(has_user_messages=False, work_dir="")
        await asyncio.sleep(0)
        client.publish_session(has_user_messages=True)

    monkeypatch.setattr(client, "start", start)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: bool(terminal.records()))
            pipe.send_text("/exit\r")
            await asyncio.wait_for(task, 3)

    asyncio.run(run())
    assert terminal.commands() == [["klaude", "-r", "sess-1"]]


def test_keyboard_interrupt_exiting_runner_clears_resume_record(
    monkeypatch: pytest.MonkeyPatch, resume_tui: tuple[_ResumeRuntime, _Terminal]
) -> None:
    client, terminal = resume_tui
    client.owned_tasks_running = True

    async def interrupt(*_args: object) -> None:
        await _wait_until(lambda: bool(terminal.records()))
        raise KeyboardInterrupt

    monkeypatch.setattr(runner.PromptToolkitInput, "start", interrupt)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            await runner.run_local("sess-1", resume_token=_TOKEN, resume_executable="klaude")

    asyncio.run(run())
    assert client.closed
    assert terminal.records()[-1]["clear"] == "1"


@pytest.mark.parametrize("phase", ["client-start", "input-start", "submit"])
def test_unhandled_failure_preserves_resume_record(
    monkeypatch: pytest.MonkeyPatch, resume_tui: tuple[_ResumeRuntime, _Terminal], phase: str
) -> None:
    client, terminal = resume_tui

    async def fail(*_args: object) -> None:
        await _wait_until(lambda: bool(terminal.records()))
        raise LookupError("test failure")

    async def fail_client_start() -> None:
        client.publish_session(has_user_messages=False)
        await fail()

    if phase == "client-start":
        monkeypatch.setattr(client, "start", fail_client_start)
    elif phase == "input-start":
        monkeypatch.setattr(runner.PromptToolkitInput, "start", fail)
    else:
        monkeypatch.setattr(client, "submit", fail)

    async def run() -> None:
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            if phase == "submit":
                pipe.send_text("hello\r")
            with pytest.raises(LookupError, match="test failure"):
                await asyncio.wait_for(task, 3)

    asyncio.run(run())
    assert client.closed
    assert terminal.commands() == [["klaude"]]
    assert all("clear" not in record for record in terminal.records())


def test_sigcont_republishes_current_resume_target(resume_tui: tuple[_ResumeRuntime, _Terminal]) -> None:
    _, terminal = resume_tui

    async def run() -> None:
        previous_handler = signal.getsignal(signal.SIGCONT)
        with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
            task = _start_tui()
            await _wait_until(lambda: len(terminal.commands()) == 1)
            pipe.send_text("hello\r")
            await _wait_until(lambda: len(terminal.commands()) == 2)
            signal.raise_signal(signal.SIGCONT)
            await _wait_until(lambda: len(terminal.commands()) == 3)
            pipe.close()
            await asyncio.wait_for(task, 3)
        assert signal.getsignal(signal.SIGCONT) == previous_handler

    asyncio.run(run())
    assert terminal.commands() == [["klaude"], ["klaude", "-r", "sess-1"], ["klaude", "-r", "sess-1"]]
    assert all("clear" not in record for record in terminal.records())


def test_sigcont_preserves_host_asyncio_handler(resume_tui: tuple[_ResumeRuntime, _Terminal]) -> None:
    _, terminal = resume_tui

    async def run() -> None:
        received = asyncio.Event()
        loop = asyncio.get_running_loop()
        loop.add_signal_handler(signal.SIGCONT, received.set)
        try:
            with create_pipe_input() as pipe, create_app_session(input=pipe, output=DummyOutput()):
                task = _start_tui()
                await _wait_until(lambda: bool(terminal.records()))
                try:
                    signal.raise_signal(signal.SIGCONT)
                    await asyncio.wait_for(received.wait(), 1)
                finally:
                    pipe.close()
                    await asyncio.wait_for(task, 3)
            received.clear()
            signal.raise_signal(signal.SIGCONT)
            await asyncio.wait_for(received.wait(), 1)
        finally:
            loop.remove_signal_handler(signal.SIGCONT)

    asyncio.run(run())
    assert terminal.commands() == [["klaude"]]
