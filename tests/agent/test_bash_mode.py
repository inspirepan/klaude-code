from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path
from typing import Any

import pytest

from klaude_code.agent.bash_mode import run_bash_command
from klaude_code.protocol import events
from klaude_code.session.session import Session

pytestmark = pytest.mark.usefixtures("isolated_home")


def arun(coro: Any) -> Any:
    return asyncio.run(coro)


def _run_and_collect_output(*, session: Session, session_id: str, command: str) -> str:
    emitted: list[events.Event] = []

    async def _emit(evt: events.Event) -> None:
        emitted.append(evt)

    arun(run_bash_command(emit_event=_emit, session=session, session_id=session_id, command=command))

    chunks = [evt.content for evt in emitted if isinstance(evt, events.BashCommandOutputDeltaEvent)]
    return "".join(chunks)


def test_bash_mode_pwd_uses_session_work_dir_with_interactive_shell(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify that bash mode uses an interactive login shell (for alias support)
    and that the subprocess cwd is still the session work_dir."""
    real_bash = shutil.which("bash")
    if real_bash is None:
        pytest.skip("bash is required")

    monkeypatch.setenv("SHELL", real_bash)

    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    session = Session.create(work_dir=work_dir)

    output = _run_and_collect_output(session=session, session_id="s1", command="pwd")

    assert str(work_dir) in output.splitlines()


def test_bash_mode_runs_basic_echo(monkeypatch: pytest.MonkeyPatch) -> None:
    real_bash = shutil.which("bash")
    if real_bash is None:
        pytest.skip("bash is required")

    monkeypatch.setenv("SHELL", real_bash)
    session = Session.create(work_dir=Path.cwd())

    output = _run_and_collect_output(session=session, session_id="s1", command="echo klaude-bash-smoke")

    assert "klaude-bash-smoke" in output


def test_bash_mode_strips_osc7577_token_from_child_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    real_bash = shutil.which("bash")
    if real_bash is None:
        pytest.skip("bash is required")

    monkeypatch.setenv("SHELL", real_bash)
    monkeypatch.setenv("OSC7577_TOKEN", "test-token")
    monkeypatch.setenv("KLAUDE_TEST_SHELL_ENV", "kept")
    session = Session.create(work_dir=tmp_path)

    output = _run_and_collect_output(
        session=session,
        session_id=session.id,
        command='printf "%s|%s\\n" "${OSC7577_TOKEN-unset}" "$KLAUDE_TEST_SHELL_ENV"',
    )

    assert "unset|kept" in output.splitlines()
    assert os.environ["OSC7577_TOKEN"] == "test-token"
