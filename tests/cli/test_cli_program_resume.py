import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import typer
from click.testing import _NamedTextIOWrapper
from typer.testing import CliRunner

from klaude_code.app.session_lease import SessionInUseError
from klaude_code.cli import main as cli_main
from klaude_code.config.model_matcher import ModelMatchResult
from klaude_code.log import debug_json
from klaude_code.tui.command import model_picker
from klaude_code.tui.command.model_picker import ModelSelectResult, ModelSelectStatus
from klaude_code.tui.terminal.program_resume import ResumeToken

_TOKEN = "test-program-resume-token"


@pytest.mark.parametrize("args", [["--version"], ["help"], ["cost"], ["run", "hello"]])
def test_non_interactive_cli_strips_resume_token_without_loading_reporter(args: list[str]) -> None:
    script = """
import os
import sys
from klaude_code.cli import headless_cmd
from klaude_code.cli.main import app

def api(*args, **kwargs):
    assert 'OSC7577_TOKEN' not in os.environ
    return {'session_id': 'test-session'}

headless_cmd._api = api
headless_cmd._read_piped_stdin = lambda **kwargs: ''
app(sys.argv[1:], standalone_mode=False)
assert 'OSC7577_TOKEN' not in os.environ
assert 'klaude_code.tui.terminal.program_resume' not in sys.modules
"""
    result = subprocess.run(
        [sys.executable, "-c", script, *args],
        env={**os.environ, "OSC7577_TOKEN": _TOKEN},
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture
def interactive_cli(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    monkeypatch.setattr(_NamedTextIOWrapper, "isatty", lambda _: True)
    monkeypatch.setattr(cli_main, "prepare_debug_logging", lambda _: (False, None))
    monkeypatch.setattr("klaude_code.tui.terminal.title.update_terminal_title", lambda: None)
    monkeypatch.setattr("klaude_code.skill.builtin_sync.sync_builtin_skills", lambda: None)
    run_local = AsyncMock()
    monkeypatch.setattr("klaude_code.tui.runner.run_local", run_local)
    return run_local


@pytest.mark.parametrize("in_venv", [False, True])
def test_interactive_cli_uses_startup_executable_and_consumes_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, interactive_cli: AsyncMock, in_venv: bool
) -> None:
    executable = tmp_path / "klaude"
    executable.touch(mode=0o755)
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["./klaude"])
    monkeypatch.setenv("PATH", str(tmp_path))
    if in_venv:
        monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path))
    else:
        monkeypatch.delenv("VIRTUAL_ENV", raising=False)

    def pick_model(**_kwargs: object) -> ModelSelectResult:
        token_present = "OSC7577_TOKEN" in os.environ
        assert not token_present
        monkeypatch.chdir(other_dir)
        monkeypatch.setenv("PATH", str(other_dir))
        monkeypatch.setenv("VIRTUAL_ENV", str(other_dir if in_venv else tmp_path))
        monkeypatch.setattr(sys, "argv", ["other-executable"])
        return ModelSelectResult(status=ModelSelectStatus.SELECTED, model="fake-model")

    monkeypatch.setattr("klaude_code.tui.command.model_picker.select_model_interactive", pick_model)
    runner = CliRunner()

    result = runner.invoke(cli_main.app, ["-m", "fake-model"], env={"OSC7577_TOKEN": _TOKEN})
    assert result.exit_code == 0, result.exception
    assert interactive_cli.await_args is not None
    assert interactive_cli.await_args.kwargs["resume_executable"] == (str(executable) if in_venv else "klaude")
    token = interactive_cli.await_args.kwargs["resume_token"]
    assert isinstance(token, ResumeToken)
    assert token.value == _TOKEN

    result = runner.invoke(cli_main.app, ["-m", "fake-model"], env={"OSC7577_TOKEN": None})
    assert result.exit_code == 0, result.exception
    assert interactive_cli.await_count == 2
    assert interactive_cli.await_args.kwargs["resume_token"] is None
    assert interactive_cli.await_args.kwargs["resume_executable"] is None


def test_startup_snapshot_redacts_token(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshots: list[tuple[str, str, str]] = []

    def inspect_startup(*_args: object, **_kwargs: object) -> None:
        startup = cli_main._resume_startup.get()
        assert startup is not None
        snapshots.append((repr(startup), str(startup), debug_json(startup)))

    monkeypatch.setattr(cli_main.TyperGroup, "main", inspect_startup)
    result = CliRunner().invoke(cli_main.app, [], env={"OSC7577_TOKEN": _TOKEN})
    assert result.exit_code == 0, result.exception
    assert len(snapshots) == 1
    assert all(_TOKEN not in rendered for rendered in snapshots[0])


@pytest.mark.parametrize("picker", ["model", "history", "default-model"])
def test_startup_picker_cancellation(monkeypatch: pytest.MonkeyPatch, interactive_cli: AsyncMock, picker: str) -> None:
    clear = Mock()
    monkeypatch.setattr("klaude_code.tui.terminal.program_resume.clear_resume_record_sync", clear)
    if picker == "history":
        select = Mock(return_value=None)
        monkeypatch.setattr("klaude_code.cli.history.select_history", select)
        args = ["-r"]
    else:
        config = SimpleNamespace(main_model=None, iter_model_config_candidates=lambda _: [])
        monkeypatch.setattr("klaude_code.config.load_config", lambda: config)
        monkeypatch.setattr(model_picker, "load_config", lambda: config)
        monkeypatch.setattr(
            model_picker,
            "match_model_from_config",
            lambda _: ModelMatchResult(matched_model=None, filtered_models=[], filter_hint=None),
        )
        monkeypatch.setattr("klaude_code.tui.terminal.selector.build_model_select_items", lambda *_a, **_k: [Mock()])
        select = Mock(return_value=None)
        monkeypatch.setattr("klaude_code.tui.terminal.selector.select_one", select)
        args = ["-m"] if picker == "model" else []

    result = CliRunner().invoke(cli_main.app, args, env={"OSC7577_TOKEN": _TOKEN})
    select.assert_called_once()
    interactive_cli.assert_not_awaited()
    assert result.exit_code == (1 if picker == "default-model" else 0), result.exception
    clear.assert_called_once()
    token = clear.call_args.kwargs["token"]
    assert isinstance(token, ResumeToken)
    assert token.value == _TOKEN


@pytest.mark.parametrize("error", [SessionInUseError("leased"), ValueError("invalid session"), typer.Exit(1)])
def test_startup_errors_preserve_resume_record(
    monkeypatch: pytest.MonkeyPatch, interactive_cli: AsyncMock, error: Exception
) -> None:
    clear = Mock()
    monkeypatch.setattr("klaude_code.tui.terminal.program_resume.clear_resume_record_sync", clear)
    monkeypatch.setattr(
        model_picker,
        "select_model_interactive",
        lambda **_: ModelSelectResult(status=ModelSelectStatus.SELECTED, model="fake-model"),
    )
    interactive_cli.side_effect = error
    result = CliRunner().invoke(cli_main.app, ["-m"], env={"OSC7577_TOKEN": _TOKEN})
    assert result.exit_code == 1, result.exception
    interactive_cli.assert_awaited_once()
    clear.assert_not_called()
