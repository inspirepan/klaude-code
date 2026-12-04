import asyncio
import base64
import hashlib
import io
import os
import threading
import tty
from pathlib import Path
from typing import TextIO

import pytest

import klaude_code.tui.terminal.program_resume as resume_module
from klaude_code.log import debug_json
from klaude_code.tui.terminal.program_resume import (
    MAX_RECOMMENDED_BYTES,
    OSC7577_TOKEN_ENV,
    ProgramResumeReporter,
    ResumeToken,
    build_resume_sequence,
    clear_resume_record_sync,
    is_valid_token,
    resolve_resume_executable,
)

_TOKEN = "dummy-token-replace-me"
_PID = 123
_OSC = "\x1b]7577;"
_ST = "\x1b\\"


@pytest.mark.parametrize(
    ("pid", "argv", "cwd", "expected"),
    [
        pytest.param(
            74877,
            ["nvim", "-S", "/home/user/.local/state/nvim/sessions/8f2c1d.vim"],
            None,
            "pid=74877:time=1795543200:argv=bnZpbQ==,LVM=,"
            "L2hvbWUvdXNlci8ubG9jYWwvc3RhdGUvbnZpbS9zZXNzaW9ucy84ZjJjMWQudmlt"
            ":mac=9dbb99bfb856749a87563839d7ce9062818d78cf25909db93f309e0cd3b1909b",
            id="neovim-report",
        ),
        pytest.param(
            74877,
            None,
            None,
            "pid=74877:time=1795543200:clear=1:mac=c30603369f98fef581a4098be889175b0c74f0641e49f8b25f4326cb38f97c93",
            id="neovim-clear",
        ),
        pytest.param(
            74877,
            ["lazygit"],
            "/home/user/src/project",
            "pid=74877:time=1795543200:argv=bGF6eWdpdA==:cwd=L2hvbWUvdXNlci9zcmMvcHJvamVjdA=="
            ":mac=35cb909805c380336efd3689a125acc774a9dec8422a1d21492ebec06ca758e1",
            id="lazygit",
        ),
        pytest.param(
            90412,
            ["resume-wrap", "ssh", "devbox"],
            None,
            "pid=90412:time=1795543200:argv=cmVzdW1lLXdyYXA=,c3No,ZGV2Ym94"
            ":mac=e76149d0ba54a83570ffab0583867dacdfa23928ba9d18604f0badea88b62b65",
            id="resume-wrap",
        ),
    ],
)
def test_official_vectors(pid: int, argv: list[str] | None, cwd: str | None, expected: str) -> None:
    sequence = build_resume_sequence(
        pid=pid, timestamp=1795543200, token=_TOKEN, argv=argv, cwd=cwd, clear=argv is None
    )
    assert sequence.encode() == f"{_OSC}{expected}{_ST}".encode()
    assert _TOKEN not in sequence


@pytest.mark.parametrize(
    ("token", "valid"),
    [
        (None, False),
        ("", False),
        ("a" * 21, False),
        ("a" * 22, True),
        ("A_0-" * 16, True),
        ("a" * 65, False),
        ("a" * 22 + "\n", False),
        (":" + "a" * 21, False),
        (" " + "a" * 21, False),
        ("é" + "a" * 21, False),
    ],
)
def test_token_validation(token: str | None, valid: bool) -> None:
    assert OSC7577_TOKEN_ENV == "OSC7577_TOKEN"
    assert is_valid_token(token) is valid


def test_invalid_token_is_absent_from_errors() -> None:
    invalid_token = _TOKEN + ":"
    with pytest.raises(ValueError) as encoding_error:
        build_resume_sequence(pid=_PID, timestamp=100, token=invalid_token, argv=["klaude"])
    with pytest.raises(ValueError) as reporter_error:
        ProgramResumeReporter(io.StringIO(), token=invalid_token, executable="klaude")
    assert _TOKEN not in str(encoding_error.value)
    assert _TOKEN not in str(reporter_error.value)


def test_wrapped_token_is_redacted_and_signs_the_same_record() -> None:
    token = ResumeToken(_TOKEN)
    assert token.value == _TOKEN
    assert str(token) == repr(token) == "<ResumeToken REDACTED>"
    assert _TOKEN not in debug_json({"resume": [token]})
    assert is_valid_token(token)
    assert not is_valid_token(ResumeToken("invalid"))
    _assert_record(build_resume_sequence(pid=_PID, timestamp=100, token=token, clear=True), timestamp=100)


@pytest.mark.parametrize(
    ("argv", "cwd", "clear"),
    [
        (None, None, False),
        ([], None, False),
        ([], None, True),
        (["klaude"], None, True),
        (None, "/workspace", True),
        (["klaude"] * 65, None, False),
        ([""], None, False),
        (["-klaude"], None, False),
        (["./klaude"], None, False),
        (["bin/klaude"], None, False),
        (["klaude", "\x00"], None, False),
        (["klaude", "\x1f"], None, False),
        (["klaude", "\x7f"], None, False),
        (["klaude", "\x80"], None, False),
        (["klaude", "\x9f"], None, False),
        (["klaude", "\ud800"], None, False),
        (["klaude"], "", False),
        (["klaude"], "relative", False),
        (["klaude"], "/with\ncontrol", False),
    ],
)
def test_invalid_resume_target(argv: list[str] | None, cwd: str | None, clear: bool) -> None:
    with pytest.raises(ValueError):
        build_resume_sequence(pid=_PID, timestamp=100, token=_TOKEN, argv=argv, cwd=cwd, clear=clear)


@pytest.mark.parametrize(("pid", "timestamp"), [(0, 1), (-1, 1), (1, 0), (1, -1), (True, 1)])
def test_invalid_pid_or_timestamp(pid: int, timestamp: int) -> None:
    with pytest.raises(ValueError):
        build_resume_sequence(pid=pid, timestamp=timestamp, token=_TOKEN, clear=True)


def test_maximum_argv_with_unicode_and_empty_argument() -> None:
    argv = ["/bin/klaude", "会话", *([""] * 62)]
    sequence = build_resume_sequence(pid=_PID, timestamp=100, token=_TOKEN, argv=argv, cwd="/工作区")
    _assert_record(sequence, timestamp=100, argv=argv, cwd="/工作区")


def test_resolve_executable_from_path_and_relative_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path_bin = tmp_path / "bin"
    venv_bin = tmp_path / ".venv" / "bin"
    path_bin.mkdir()
    venv_bin.mkdir(parents=True)
    on_path = path_bin / "klaude"
    in_venv = venv_bin / "klaude"
    for executable in (on_path, in_venv):
        executable.touch(mode=0o700)
    alias = tmp_path / "klaude"
    alias.symlink_to(on_path)

    search_path = str(path_bin)
    assert resolve_resume_executable("klaude", path_env=search_path) == "klaude"
    assert resolve_resume_executable(str(on_path), path_env=search_path) == "klaude"
    assert resolve_resume_executable("./klaude", cwd=tmp_path, path_env=search_path) == "klaude"
    assert resolve_resume_executable(str(in_venv), path_env=search_path) == str(in_venv.resolve())
    assert resolve_resume_executable(".venv/bin/klaude", cwd=tmp_path, path_env=search_path) == str(in_venv.resolve())

    monkeypatch.setattr(resume_module.sys, "argv", [str(in_venv)])
    assert resolve_resume_executable(path_env=search_path) == str(in_venv.resolve())
    monkeypatch.setattr(resume_module.sys, "argv", [])
    assert resolve_resume_executable(path_env=search_path) is None


def test_resolve_rejects_unusable_executables(tmp_path: Path) -> None:
    (tmp_path / "not-executable").touch(mode=0o600)
    for name in ("-foo", "bad\nname", " padded "):
        (tmp_path / name).touch(mode=0o700)
    (tmp_path / "directory").mkdir()
    for raw in ("", "missing", "not-executable", "./not-executable", "./directory", "-foo", "bad\nname", "./bad\nname"):
        assert resolve_resume_executable(raw, cwd=tmp_path, path_env=str(tmp_path)) is None
    assert resolve_resume_executable(" padded ", path_env=str(tmp_path)) == " padded "
    assert resolve_resume_executable("./-foo", cwd=tmp_path, path_env=str(tmp_path)) == str(
        (tmp_path / "-foo").resolve()
    )


def test_resolve_keeps_uv_run_venv_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    venv = tmp_path / ".venv"
    launcher = venv / "bin" / "klaude"
    launcher.parent.mkdir(parents=True)
    executable = tmp_path / "klaude"
    executable.touch(mode=0o700)
    launcher.symlink_to(executable)
    monkeypatch.setenv("VIRTUAL_ENV", str(venv))
    monkeypatch.setenv("PATH", str(launcher.parent))
    assert resolve_resume_executable("klaude") == str(launcher)
    monkeypatch.delenv("VIRTUAL_ENV")
    assert resolve_resume_executable("klaude", sys_prefix=str(venv), sys_base_prefix="/base") == str(launcher)


def test_resolve_keeps_uv_tool_command_portable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tool_venv = tmp_path / ".local/share/uv/tools/klaude-code"
    executable = tool_venv / "bin" / "klaude"
    executable.parent.mkdir(parents=True)
    executable.touch(mode=0o700)
    launcher = tmp_path / ".local/bin/klaude"
    launcher.parent.mkdir(parents=True)
    launcher.symlink_to(executable)
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.setenv("PATH", str(launcher.parent))
    assert resolve_resume_executable("klaude", sys_prefix=str(tool_venv), sys_base_prefix="/base") == "klaude"
    assert resolve_resume_executable(str(launcher), sys_prefix=str(tool_venv), sys_base_prefix="/base") == "klaude"


@pytest.mark.parametrize("relative_path", ["./bin", ".", ":/missing"])
def test_resolve_uses_startup_directory_for_relative_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_path: str
) -> None:
    startup = tmp_path / "startup"
    (startup / "bin").mkdir(parents=True)
    executable = (startup / "bin" if relative_path == "./bin" else startup) / "klaude"
    executable.touch(mode=0o700)
    monkeypatch.chdir(tmp_path)
    # Relative PATH entries depend on CWD, so keep the resolved absolute path.
    assert resolve_resume_executable("klaude", cwd=startup, path_env=relative_path) == str(executable.resolve())


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture
def terminal(monkeypatch: pytest.MonkeyPatch) -> FakeTTY:
    stream = FakeTTY()
    monkeypatch.setattr(resume_module.sys, "__stdout__", stream)
    monkeypatch.setattr(resume_module, "stdout_writable", lambda: True)
    monkeypatch.setattr(resume_module, "scrollback_write_in_flight", lambda: False)
    monkeypatch.setattr(resume_module, "_RETRY_SECONDS", 0.001)
    return stream


def _records(terminal: FakeTTY) -> list[str]:
    *records, tail = terminal.getvalue().split(_ST)
    assert tail == ""
    return [sequence + _ST for sequence in records]


async def _wait_for_records(terminal: FakeTTY, count: int) -> list[str]:
    async with asyncio.timeout(1):
        while terminal.getvalue().count(_ST) < count:
            await asyncio.sleep(0.001)
    records = _records(terminal)
    assert len(records) == count
    return records


def _assert_record(sequence: str, *, timestamp: int, argv: list[str] | None = None, cwd: str | None = None) -> None:
    assert sequence.startswith(_OSC) and sequence.endswith(_ST)
    body, mac = sequence.removeprefix(_OSC).removesuffix(_ST).rsplit(":mac=", 1)
    assert mac == hashlib.sha256(f"{body}:{_TOKEN}".encode()).hexdigest()
    assert _TOKEN not in sequence
    fields = dict(field.split("=", 1) for field in body.split(":"))
    assert fields.pop("pid") == str(_PID)
    assert fields.pop("time") == str(timestamp)
    if argv is None:
        assert fields == {"clear": "1"}
    else:
        assert [base64.b64decode(arg, validate=True).decode() for arg in fields.pop("argv").split(",")] == argv
        if cwd is not None:
            assert base64.b64decode(fields.pop("cwd"), validate=True).decode() == cwd
        assert fields == {}


def test_factory_requires_token_executable_and_tty(terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch) -> None:
    proxy = io.StringIO()
    monkeypatch.setattr(resume_module.sys, "stdout", proxy)

    async def run() -> None:
        assert ProgramResumeReporter.from_terminal(token=None, executable="klaude") is None
        assert ProgramResumeReporter.from_terminal(token="invalid", executable="klaude") is None
        assert ProgramResumeReporter.from_terminal(token=_TOKEN, executable=None) is None
        reporter = ProgramResumeReporter.from_terminal(token=ResumeToken(_TOKEN), executable="klaude")
        assert reporter is not None
        try:
            reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
            await _wait_for_records(terminal, 1)
            assert proxy.getvalue() == ""
        finally:
            await reporter.close(clear=False)
        monkeypatch.setattr(resume_module.sys, "__stdout__", None)
        assert ProgramResumeReporter.from_terminal(token=_TOKEN, executable="klaude") is None

    asyncio.run(run())


def test_session_transitions_and_flags(terminal: FakeTTY, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    cwd = str(tmp_path / "project")

    async def run() -> None:
        reporter = ProgramResumeReporter(
            terminal, token=_TOKEN, executable="klaude", vanilla=True, debug=True, pid=_PID, clock=lambda: 100
        )
        try:
            flags = ["--vanilla", "--debug"]
            reporter.report_session(session_id="s1", work_dir=Path("project"), has_user_messages=False)
            _assert_record((await _wait_for_records(terminal, 1))[-1], timestamp=100, argv=["klaude", *flags], cwd=cwd)
            reporter.report_session(session_id="s1", work_dir=cwd, has_user_messages=True)
            _assert_record(
                (await _wait_for_records(terminal, 2))[-1], timestamp=100, argv=["klaude", "-r", "s1", *flags], cwd=cwd
            )
            reporter.report_session(session_id="s2", work_dir=cwd, has_user_messages=False)
            _assert_record((await _wait_for_records(terminal, 3))[-1], timestamp=100, argv=["klaude", *flags], cwd=cwd)
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


def test_deduplication_and_force_refresh_keep_time_monotonic(terminal: FakeTTY) -> None:
    async def run() -> None:
        now = 100
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: now)
        try:
            reporter.force_refresh()
            await asyncio.sleep(0)
            assert _records(terminal) == []
            reporter.report_session(session_id="s1", work_dir=None, has_user_messages=True)
            first = (await _wait_for_records(terminal, 1))[0]
            now = 200
            reporter.report_session(session_id="s1", work_dir=None, has_user_messages=True)
            await asyncio.sleep(0)
            assert _records(terminal) == [first]
            reporter.force_refresh()
            second = (await _wait_for_records(terminal, 2))[-1]
            assert second != first
            _assert_record(second, timestamp=200, argv=["klaude", "-r", "s1"])
            now = 170
            reporter.force_refresh()
            assert (await _wait_for_records(terminal, 3))[-1] == second
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


def test_large_clock_regression_defers_refresh_until_within_window(terminal: FakeTTY) -> None:
    async def run() -> None:
        now = 200
        attempted = asyncio.Event()

        def clock() -> float:
            attempted.set()
            return now

        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=clock)
        try:
            reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
            first = (await _wait_for_records(terminal, 1))[0]
            now = 169
            attempted.clear()
            reporter.force_refresh()
            await asyncio.wait_for(attempted.wait(), timeout=1)
            assert _records(terminal) == [first]
            now = 170
            assert await _wait_for_records(terminal, 2) == [first, first]
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize("refresh", [False, True])
def test_queued_target_can_return_to_last_sent_target(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, refresh: bool
) -> None:
    async def run() -> None:
        busy = False
        probed = asyncio.Event()

        def is_writable() -> bool:
            probed.set()
            return not busy

        monkeypatch.setattr(resume_module, "stdout_writable", is_writable)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        try:
            reporter.report_session(session_id="a", work_dir=None, has_user_messages=True)
            first = (await _wait_for_records(terminal, 1))[0]
            probed.clear()
            busy = True
            reporter.report_session(session_id="b", work_dir=None, has_user_messages=True)
            await asyncio.wait_for(probed.wait(), timeout=1)
            reporter.report_session(session_id="a", work_dir=None, has_user_messages=True)
            if refresh:
                reporter.force_refresh()
            busy = False
            if refresh:
                assert await _wait_for_records(terminal, 2) == [first, first]
            else:
                await asyncio.sleep(0.01)
                assert _records(terminal) == [first]
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize("guard", ["stdout_writable", "scrollback_write_in_flight"])
def test_busy_tty_uses_latest_target_and_time(terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, guard: str) -> None:
    async def run() -> None:
        now = 100
        busy = True
        probed = asyncio.Event()

        def probe() -> bool:
            probed.set()
            return not busy if guard == "stdout_writable" else busy

        monkeypatch.setattr(resume_module, guard, probe)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: now)
        try:
            reporter.report_session(session_id="old", work_dir=None, has_user_messages=True)
            await asyncio.wait_for(probed.wait(), timeout=1)
            assert _records(terminal) == []
            reporter.report_session(session_id="new", work_dir=None, has_user_messages=True)
            now = 200
            busy = False
            _assert_record((await _wait_for_records(terminal, 1))[0], timestamp=200, argv=["klaude", "-r", "new"])
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize(("session_id", "cwd"), [("bad\nsession", None), ("s2", "/bad\x9fpath")])
def test_invalid_target_clears_active_record(terminal: FakeTTY, session_id: str, cwd: str | None) -> None:
    async def run() -> None:
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        try:
            reporter.report_session(session_id=session_id, work_dir=cwd, has_user_messages=True)
            await asyncio.sleep(0)
            assert _records(terminal) == []
            reporter.report_session(session_id="s1", work_dir=None, has_user_messages=True)
            await _wait_for_records(terminal, 1)
            reporter.report_session(session_id=session_id, work_dir=cwd, has_user_messages=True)
            _assert_record((await _wait_for_records(terminal, 2))[-1], timestamp=100)
        finally:
            await reporter.close(clear=True)
        records = _records(terminal)
        assert len(records) == 3
        _assert_record(records[-1], timestamp=100)

    asyncio.run(run())


@pytest.mark.parametrize("with_previous", [True, False])
def test_large_report_clears_previous_record_first(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, with_previous: bool
) -> None:
    async def run() -> None:
        now = 100
        block_after_clear = with_previous
        monkeypatch.setattr(
            resume_module, "stdout_writable", lambda: not block_after_clear or len(_records(terminal)) < 2
        )
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: now)
        try:
            if with_previous:
                reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
                await _wait_for_records(terminal, 1)
            now = 200
            session_id = "s" * MAX_RECOMMENDED_BYTES
            reporter.report_session(session_id=session_id, work_dir=None, has_user_messages=True)
            if with_previous:
                _assert_record((await _wait_for_records(terminal, 2))[-1], timestamp=200)
                now = 300
                block_after_clear = False
            records = await _wait_for_records(terminal, 3 if with_previous else 1)
            _assert_record(records[-1], timestamp=now, argv=["klaude", "-r", session_id])
            assert len(records[-1].encode()) > MAX_RECOMMENDED_BYTES
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize(("clear", "with_previous"), [(True, True), (True, False), (False, True), (False, False)])
def test_close_clears_even_before_first_report(terminal: FakeTTY, clear: bool, with_previous: bool) -> None:
    async def run() -> None:
        now = 100
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: now)
        reporter.report_session(session_id="s1", work_dir=None, has_user_messages=True)
        if with_previous:
            await _wait_for_records(terminal, 1)
        now = 200
        await reporter.close(clear=clear)
        await reporter.close(clear=True)
        reporter.report_session(session_id="s2", work_dir=None, has_user_messages=True)
        reporter.force_refresh()
        await asyncio.sleep(0)
        records = _records(terminal)
        assert len(records) == int(with_previous) + int(clear)
        if clear:
            _assert_record(records[-1], timestamp=200)

    asyncio.run(run())


@pytest.mark.parametrize("unblocks", [True, False])
def test_close_retries_clear_while_tty_is_busy(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, unblocks: bool
) -> None:
    if not unblocks:
        monkeypatch.setattr(resume_module, "_CLOSE_TIMEOUT_SECONDS", 0.01)

    async def run() -> None:
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
        await _wait_for_records(terminal, 1)
        busy = True
        probed = asyncio.Event()

        def is_writable() -> bool:
            probed.set()
            return not busy

        monkeypatch.setattr(resume_module, "stdout_writable", is_writable)
        closing = asyncio.create_task(reporter.close(clear=True))
        await asyncio.wait_for(probed.wait(), timeout=1)
        assert len(_records(terminal)) == 1
        if unblocks:
            busy = False
        await asyncio.wait_for(closing, timeout=1)
        busy = False
        await asyncio.sleep(0.01)
        records = _records(terminal)
        assert len(records) == (2 if unblocks else 1)
        if unblocks:
            _assert_record(records[-1], timestamp=100)

    asyncio.run(run())


@pytest.mark.parametrize("write_error", [False, True])
def test_zero_progress_retries_with_fresh_time(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, write_error: bool
) -> None:
    async def run() -> None:
        now = 100
        failed = asyncio.Event()
        original_write = terminal.write
        logs: list[str] = []

        def write(sequence: str) -> int:
            if not failed.is_set():
                failed.set()
                if write_error:
                    raise OSError(_TOKEN)
                return 0
            return original_write(sequence)

        monkeypatch.setattr(terminal, "write", write)
        monkeypatch.setattr(resume_module, "log_debug", lambda message, **kwargs: logs.append(message))
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: now)
        try:
            reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
            await asyncio.wait_for(failed.wait(), timeout=1)
            now = 200
            _assert_record((await _wait_for_records(terminal, 1))[0], timestamp=200, argv=["klaude"])
            assert bool(logs) is write_error
            assert all(_TOKEN not in message for message in logs)
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize("close", [False, True])
def test_partial_write_finishes_original_sequence_before_next_write(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, close: bool
) -> None:
    async def run() -> None:
        now = 100
        partial = asyncio.Event()
        blocked = True
        original_write = terminal.write

        def write(chunk: str) -> int:
            if not partial.is_set():
                partial.set()
                return original_write(chunk[:17])
            return 0 if blocked else original_write(chunk)

        monkeypatch.setattr(terminal, "write", write)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: now)
        try:
            reporter.report_session(session_id="old", work_dir=None, has_user_messages=True)
            await asyncio.wait_for(partial.wait(), timeout=1)
            assert len(terminal.getvalue()) == 17
            now = 200
            blocked = False
            if close:
                await reporter.close(clear=True)
            else:
                reporter.report_session(session_id="new", work_dir=None, has_user_messages=True)
            first, second = await _wait_for_records(terminal, 2)
            _assert_record(first, timestamp=100, argv=["klaude", "-r", "old"])
            _assert_record(second, timestamp=200, argv=None if close else ["klaude", "-r", "new"])
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


def test_write_is_accounted_for_when_flush_fails(terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        def fail_flush() -> None:
            raise OSError(_TOKEN)

        monkeypatch.setattr(terminal, "flush", fail_flush)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        try:
            reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
            first = (await _wait_for_records(terminal, 1))[0]
            reporter.report_session(session_id="\n", work_dir=None, has_user_messages=True)
            assert (await _wait_for_records(terminal, 2))[0] == first
            _assert_record(_records(terminal)[-1], timestamp=100)
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


def test_invalid_target_replaces_queued_initial_report_without_clearing(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        busy = True
        probed = asyncio.Event()

        def is_writable() -> bool:
            probed.set()
            return not busy

        monkeypatch.setattr(resume_module, "stdout_writable", is_writable)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        try:
            reporter.report_session(session_id="valid", work_dir=None, has_user_messages=True)
            await asyncio.wait_for(probed.wait(), timeout=1)
            reporter.report_session(session_id="\n", work_dir=None, has_user_messages=True)
            busy = False
            await asyncio.sleep(0.01)
            assert terminal.getvalue() == ""
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


@pytest.mark.parametrize("use_callback", [False, True])
def test_termination_suppresses_queued_clear(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch, use_callback: bool
) -> None:
    async def run() -> None:
        suppressed = False
        busy = False
        probed = asyncio.Event()

        def is_writable() -> bool:
            probed.set()
            return not busy

        monkeypatch.setattr(resume_module, "stdout_writable", is_writable)
        reporter = ProgramResumeReporter.from_terminal(
            token=_TOKEN, executable="klaude", should_suppress=(lambda: suppressed) if use_callback else None
        )
        assert reporter is not None
        try:
            reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
            first = (await _wait_for_records(terminal, 1))[0]
            probed.clear()
            busy = True
            closing = asyncio.create_task(reporter.close(clear=True))
            await asyncio.wait_for(probed.wait(), timeout=1)
            if use_callback:
                suppressed = True
            else:
                reporter.suppress_writes()
            busy = False
            await asyncio.wait_for(closing, timeout=0.25)
            assert _records(terminal) == [first]
        finally:
            await reporter.close(clear=False)

    asyncio.run(run())


def test_suppressed_reporter_drops_queued_report_and_close(terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        probed = asyncio.Event()

        def is_writable() -> bool:
            probed.set()
            return False

        monkeypatch.setattr(resume_module, "stdout_writable", is_writable)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        reporter.report_session(session_id=None, work_dir=None, has_user_messages=False)
        await asyncio.wait_for(probed.wait(), timeout=1)
        reporter.suppress_writes()
        monkeypatch.setattr(resume_module, "stdout_writable", lambda: True)
        await reporter.close(clear=True)
        assert terminal.getvalue() == ""

    asyncio.run(run())


def test_sync_clear_requires_valid_token_and_tty(terminal: FakeTTY) -> None:
    assert not clear_resume_record_sync(token=None)
    assert not clear_resume_record_sync(token=ResumeToken("invalid"))
    assert not clear_resume_record_sync(token=_TOKEN, stream=io.StringIO())
    assert terminal.getvalue() == ""
    assert clear_resume_record_sync(token=ResumeToken(_TOKEN), pid=_PID, clock=lambda: 100)
    [record] = _records(terminal)
    _assert_record(record, timestamp=100)


def test_real_pty_backpressure_preserves_event_loop_and_close_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        os.set_blocking(master, False)
        os.set_blocking(slave, False)
        for chunk in (b"x" * 4096, b"x"):
            with pytest.raises(BlockingIOError):
                while True:
                    os.write(slave, chunk)
        os.set_blocking(slave, True)

        def drain_pty() -> None:
            # Unblock a regressed blocking writer so the test can fail.
            try:
                while os.read(master, 65536):
                    pass
            except BlockingIOError:
                pass

        with os.fdopen(os.dup(slave), "w") as stream:
            assert not clear_resume_record_sync(token=_TOKEN, stream=stream)

            async def run() -> None:
                attempted = asyncio.Event()

                def optimistic_probe() -> bool:
                    attempted.set()
                    return True

                # Simulate the PTY filling between the readiness probe and the write.
                monkeypatch.setattr(resume_module, "stdout_writable", optimistic_probe)
                reporter = ProgramResumeReporter(stream, token=_TOKEN, executable="klaude")
                start = asyncio.get_running_loop().time()
                try:
                    reporter.report_session(session_id="s" * 1100, work_dir=None, has_user_messages=True)
                    await asyncio.wait_for(attempted.wait(), timeout=0.25)
                    assert asyncio.get_running_loop().time() - start < 0.25
                    start = asyncio.get_running_loop().time()
                    closing = asyncio.create_task(reporter.close(clear=True))
                    await asyncio.sleep(0.01)
                    assert not closing.done()
                    await asyncio.wait_for(closing, timeout=0.9)
                    elapsed = asyncio.get_running_loop().time() - start
                    assert resume_module._CLOSE_TIMEOUT_SECONDS <= elapsed < 0.9
                    assert os.get_blocking(slave)
                finally:
                    await reporter.close(clear=False)

            watchdog = threading.Timer(1.5, drain_pty)
            watchdog.start()
            try:
                asyncio.run(run())
            finally:
                watchdog.cancel()
                watchdog.join()
    finally:
        os.close(master)
        os.close(slave)


def test_partial_write_blocks_other_tty_writers_until_complete(
    terminal: FakeTTY, monkeypatch: pytest.MonkeyPatch
) -> None:
    from klaude_code.tui.terminal import tty_state

    async def run() -> None:
        partial = asyncio.Event()
        blocked = True
        original_write = terminal.write

        def write(chunk: str) -> int:
            if not partial.is_set():
                partial.set()
                return original_write(chunk[:12])
            return 0 if blocked else original_write(chunk)

        monkeypatch.setattr(terminal, "write", write)
        monkeypatch.setattr(resume_module, "scrollback_write_in_flight", tty_state.scrollback_write_in_flight)
        reporter = ProgramResumeReporter(terminal, token=_TOKEN, executable="klaude", pid=_PID, clock=lambda: 100)
        try:
            assert not tty_state.scrollback_write_in_flight()
            reporter.report_session(session_id="sess", work_dir=None, has_user_messages=True)
            await asyncio.wait_for(partial.wait(), timeout=1)
            assert tty_state.scrollback_write_in_flight()
            blocked = False
            await _wait_for_records(terminal, 1)
            assert not tty_state.scrollback_write_in_flight()
        finally:
            await reporter.close(clear=False)
            assert not tty_state.scrollback_write_in_flight()

    asyncio.run(run())


def test_sync_clear_finishes_partial_write_on_real_pty(monkeypatch: pytest.MonkeyPatch) -> None:
    master, slave = os.openpty()
    try:
        tty.setraw(slave)
        os.set_blocking(master, False)
        original_write = resume_module._write_resume_chunk
        calls = 0

        def partial_then_retry(stream: TextIO, fd: int | None, payload: bytes, offset: int) -> int:
            nonlocal calls
            calls += 1
            if calls == 1:
                return original_write(stream, fd, payload[:24], 0)
            if calls == 2:
                return 0
            return original_write(stream, fd, payload, offset)

        monkeypatch.setattr(resume_module, "_write_resume_chunk", partial_then_retry)
        with os.fdopen(os.dup(slave), "w") as stream:
            assert clear_resume_record_sync(token=_TOKEN, pid=_PID, stream=stream, clock=lambda: 100)
        assert calls == 3
        expected = build_resume_sequence(pid=_PID, timestamp=100, token=_TOKEN, clear=True).encode("ascii")
        assert os.read(master, 4096) == expected
    finally:
        os.close(master)
        os.close(slave)
