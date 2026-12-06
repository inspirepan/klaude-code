from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest
from _pytest.monkeypatch import MonkeyPatch

import klaude_code.update as update
from klaude_code.cli import self_update


def test_startup_upgrade_reexecutes_verified_entry_with_original_arguments(monkeypatch: MonkeyPatch) -> None:
    entry = Path("/verified/klaude")
    upgrade = Mock(
        return_value=update.UpgradeResult(status="updated", new_version="1.2.3", revision="abcd1234", entry_point=entry)
    )
    execve = Mock()
    monkeypatch.delenv("_KLAUDE_STARTUP_UPGRADED", raising=False)
    monkeypatch.setattr(update, "try_startup_git_upgrade", upgrade)
    monkeypatch.setattr(self_update.os, "execve", execve)

    self_update.apply_startup_upgrade(["-r", "session 1"], resume_token="token")
    executable, args, env = execve.call_args.args
    assert executable == str(entry)
    assert args == [str(entry), "-r", "session 1"]
    assert env["OSC7577_TOKEN"] == "token"

    monkeypatch.setenv("_KLAUDE_STARTUP_UPGRADED", env["_KLAUDE_STARTUP_UPGRADED"])
    self_update.apply_startup_upgrade(["-r", "session 1"], resume_token="token")
    upgrade.assert_called_once()
    execve.assert_called_once()


def test_print_version_uses_display_version(monkeypatch: MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setattr(update, "get_display_version", lambda: "1.2.3 (editable)")

    self_update.version_command()

    assert capsys.readouterr().out == "klaude-code 1.2.3 (editable)\n"


def test_upgrade_command_reports_git_check_failure(monkeypatch: MonkeyPatch) -> None:
    def fail() -> None:
        raise RuntimeError("git fetch origin main failed; update status is unknown")

    monkeypatch.setattr(update, "check_for_updates_blocking", fail)
    with pytest.raises(self_update.typer.Exit) as exc:
        self_update.upgrade_command(check=True)
    assert exc.value.exit_code == 1
