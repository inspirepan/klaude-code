from __future__ import annotations

import fcntl
import json
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

import klaude_code.update as update
from klaude_code.cli import self_update


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    writer = tmp_path / "writer"
    subprocess.run(["git", "init", "-q", "-b", "main", str(writer)], check=True)
    _git(writer, "config", "user.name", "Test")
    _git(writer, "config", "user.email", "test@example.com")
    (writer / "pyproject.toml").write_text('[project]\nname = "klaude-code"\nversion = "1.2.3"\n')
    (writer / "src.txt").write_text("old")
    (writer / "stable.txt").write_text("old")
    (writer / "src" / "klaude_code").mkdir(parents=True)
    (writer / "src" / "klaude_code" / "__init__.py").write_text("")
    _git(writer, "add", ".")
    _git(writer, "commit", "-qm", "initial")
    _git(writer, "remote", "add", "origin", str(origin))
    _git(writer, "push", "-q", "origin", "main")
    repo = tmp_path / "checkout"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(origin), str(repo)], check=True)
    (writer / "src.txt").write_text("new")
    _git(writer, "add", ".")
    _git(writer, "commit", "-qm", "update")
    _git(writer, "push", "-q", "origin", "main")
    return repo


def _fake_uv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, install_fails: bool = False, version: str = "1.2.3"
) -> list[list[str]]:
    real_run = subprocess.run
    tool_dir = tmp_path / "tools"
    entry = tool_dir / "klaude-code" / "bin" / "klaude"
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text("#!/bin/sh\n")
    calls: list[list[str]] = []
    real_popen = subprocess.Popen

    def popen(args: list[str], **kwargs: Any) -> Any:
        if args == ["make", "web"]:
            calls.append(args)
            process = MagicMock()
            process.__enter__.return_value.wait.return_value = 0
            return process
        return real_popen(args, **kwargs)

    def run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(args)
        if args[:3] == ["uv", "tool", "install"]:
            return subprocess.CompletedProcess(args, 1 if install_fails else 0, stdout="", stderr="")
        if args == ["uv", "tool", "dir"]:
            return subprocess.CompletedProcess(args, 0, stdout=f"{tool_dir}\n", stderr="")
        if args == [str(entry), "--version"]:
            return subprocess.CompletedProcess(args, 0, stdout=f"klaude-code {version}\n", stderr="")
        if args[0] == str(entry.parent / "python"):
            source = next((item[-1] for item in calls if item[:3] == ["uv", "tool", "install"]), "")
            module = Path(source) / "src" / "klaude_code" / "__init__.py"
            return subprocess.CompletedProcess(
                args,
                0,
                stdout=json.dumps(
                    {
                        "version": version,
                        "url": Path(source).as_uri(),
                        "entry": ["klaude_code.cli.main:app"],
                        "module": str(module),
                    }
                ),
                stderr="",
            )
        return real_run(args, **kwargs)

    monkeypatch.setattr(update.subprocess, "run", run)
    monkeypatch.setattr(update.subprocess, "Popen", popen)
    return calls


def test_startup_upgrade_only_uses_the_installed_clones_local_opt_in(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other"
    subprocess.run(["git", "clone", "-q", "-b", "main", str(tmp_path / "origin.git"), str(other)], check=True)
    _git(other, "config", "--local", "klaude.autoUpgrade", "true")
    _git(checkout, "config", "--global", "klaude.autoUpgrade", "true")
    monkeypatch.chdir(other)
    calls = _fake_uv(monkeypatch, tmp_path)
    monkeypatch.setattr(update.sys, "prefix", str(tmp_path / "tools" / "klaude-code"))
    monkeypatch.setattr(
        update, "get_installation_info", lambda: update.InstallationInfo("1.2.3", "editable", checkout.as_uri())
    )

    assert update.try_startup_git_upgrade() is None
    assert (checkout / "src.txt").read_text() == "old"
    assert not any(args[:3] == ["uv", "tool", "install"] for args in calls)

    _git(checkout, "config", "--local", "klaude.autoUpgrade", "true")
    _git(checkout, "config", "--local", "core.worktree", str(other))
    assert update.try_startup_git_upgrade() is None
    _git(checkout, "config", "--local", "--unset", "core.worktree")
    _git(checkout, "config", "--local", "branch.main.mergeOptions", "--squash")
    writer = tmp_path / "writer"
    (writer / "web").mkdir()
    (writer / "web" / "index.html").write_text("new")
    _git(writer, "add", "web")
    _git(writer, "commit", "-qm", "viewer update")
    _git(writer, "push", "-q", "origin", "main")

    result = update.try_startup_git_upgrade()
    assert result is not None and result.performed and result.entry_point is not None
    assert _git(checkout, "rev-parse", "HEAD") == _git(writer, "rev-parse", "HEAD")
    install_args = ["uv", "tool", "install", "--force", "--editable", str(checkout.resolve())]
    assert calls.index(["make", "web"]) < calls.index(install_args)
    assert Path.cwd() == other.resolve()

    current = update.try_startup_git_upgrade()
    assert current is not None and not current.performed and current.message is None
    assert calls.count(install_args) == 1


@pytest.mark.parametrize("reason", ["dirty", "branch", "diverged", "offline"])
def test_automatic_git_upgrade_skips_without_touching_checkout(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    if reason in {"dirty", "diverged"}:
        (checkout / "local.txt").write_text("keep me")
    if reason == "branch":
        _git(checkout, "switch", "-qc", "feature")
    elif reason == "diverged":
        _git(checkout, "add", "local.txt")
        _git(checkout, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-qm", "local")
    elif reason == "offline":
        _git(checkout, "remote", "set-url", "origin", "/missing/upstream")
    before = _git(checkout, "rev-parse", "HEAD")
    calls = _fake_uv(monkeypatch, tmp_path)

    result = update.upgrade_git_install(update.INSTALL_KIND_EDITABLE, str(checkout), automatic=True)

    assert result.status == "skipped" and result.message
    assert _git(checkout, "rev-parse", "HEAD") == before
    assert _git(checkout, "stash", "list") == ""
    assert not update._git_upgrade_marker(str(checkout)).exists()
    assert not any(args[:3] == ["uv", "tool", "install"] for args in calls)


def test_startup_upgrade_requires_recovery_after_reinstall_failure(
    checkout: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fake_uv(monkeypatch, tmp_path, install_fails=True)
    first = update.upgrade_git_install(update.INSTALL_KIND_EDITABLE, str(checkout), automatic=True)
    assert first.status == "blocked"
    assert "uv tool install --force --editable ." in (first.message or "")
    assert (checkout / "src.txt").read_text() == "new"

    _fake_uv(monkeypatch, tmp_path)
    next_start = update.upgrade_git_install(update.INSTALL_KIND_EDITABLE, str(checkout), automatic=True)
    assert next_start.status == "blocked"
    recovered = update.upgrade_git_install(update.INSTALL_KIND_EDITABLE, str(checkout))
    assert recovered.performed
    assert not update._git_upgrade_marker(str(checkout)).exists()


def test_git_upgrade_stashes_untracked_and_restores_after_verification(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    (checkout / "local.txt").write_text("keep me")
    (checkout / "stable.txt").write_text("local edit")
    calls = _fake_uv(monkeypatch, tmp_path)
    result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert result.performed, result.message
    assert (checkout / "local.txt").read_text() == "keep me"
    assert (checkout / "stable.txt").read_text() == "local edit"
    assert any(args[:3] == ["uv", "tool", "install"] for args in calls)
    assert _git(checkout, "stash", "list") == ""
    assert not list((Path.home() / ".klaude" / "updates").glob("*.json"))


def test_git_upgrade_retries_install_without_losing_stash(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    (checkout / "local.txt").write_text("keep me")
    _fake_uv(monkeypatch, tmp_path, install_fails=True)
    first = update.upgrade_git_install(update.INSTALL_KIND_EDITABLE, str(checkout))
    assert not first.performed and "reinstall failed" in (first.message or "")
    assert _git(checkout, "stash", "list")
    assert list((Path.home() / ".klaude" / "updates").glob("*.json"))
    _git(checkout, "remote", "set-url", "origin", "/missing/upstream")
    _fake_uv(monkeypatch, tmp_path)
    second = update.upgrade_git_install(update.INSTALL_KIND_EDITABLE, str(checkout))
    assert second.performed, second.message
    assert (checkout / "local.txt").read_text() == "keep me"


def test_manual_upgrade_recovers_without_cached_update(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    (checkout / "local.txt").write_text("keep me")
    _fake_uv(monkeypatch, tmp_path, install_fails=True)
    assert not update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout)).performed
    _fake_uv(monkeypatch, tmp_path)
    monkeypatch.setattr(
        update,
        "get_installation_info",
        lambda: update.InstallationInfo("1.2.3", update.INSTALL_KIND_LOCAL, checkout.as_uri()),
    )
    result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert result.performed, result.message
    assert (checkout / "local.txt").read_text() == "keep me"


def test_cli_recovers_after_fetch_check_fails(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    _fake_uv(monkeypatch, tmp_path, install_fails=True)
    assert not update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout)).performed
    _fake_uv(monkeypatch, tmp_path)
    _git(checkout, "remote", "set-url", "origin", "/missing/upstream")
    monkeypatch.setattr(
        update,
        "get_installation_info",
        lambda: update.InstallationInfo("1.2.3", update.INSTALL_KIND_LOCAL, checkout.as_uri()),
    )
    monkeypatch.setattr(update, "check_for_updates_blocking", lambda: (_ for _ in ()).throw(RuntimeError("offline")))
    self_update.upgrade_command(check=False)
    assert not update._git_upgrade_marker(str(checkout)).exists()


def _persist_git_update(latest: str = "abc1234") -> None:
    update.write_persisted_update_info(
        update.PersistedUpdateInfo(
            time.time(), "1.2.3 (old)", latest, True, update.INSTALL_KIND_LOCAL, update.UPDATE_SOURCE_GIT
        )
    )


def test_detached_checkout_explains_manual_upgrade_restriction(
    checkout: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    monkeypatch.setattr(
        update,
        "get_installation_info",
        lambda: update.InstallationInfo("1.2.3", update.INSTALL_KIND_LOCAL, checkout.as_uri()),
    )
    _persist_git_update()
    _git(checkout, "checkout", "-q", "--detach")
    summary = update.get_startup_update_summary()
    assert summary is not None and "not on main" in summary.message

    _git(checkout, "checkout", "-q", "main")
    summary = update.get_startup_update_summary()
    assert summary is not None and "not on main" not in summary.message
    assert "klaude upgrade" in summary.message
    assert "auto-upgrade" not in summary.message and "next start" not in summary.message


def test_failed_manual_upgrade_preserves_update_notice(
    checkout: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    monkeypatch.setattr(
        update,
        "get_installation_info",
        lambda: update.InstallationInfo("1.2.3", update.INSTALL_KIND_LOCAL, checkout.as_uri()),
    )
    _persist_git_update()
    _git(checkout, "checkout", "-q", "-b", "feature")

    result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert not result.performed and result.message

    persisted = update._load_persisted_update_info()
    assert persisted is not None and persisted.update_available is True


def test_git_upgrade_refuses_concurrent_lock(
    checkout: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    monkeypatch.setattr(update.shutil, "which", lambda _: "/usr/bin/tool")
    key = update.hashlib.sha256(str(checkout.resolve()).encode()).hexdigest()[:24]
    path = Path.home() / ".klaude" / "updates" / f"{key}.lock"
    path.parent.mkdir(parents=True)
    with path.open("a+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert not result.performed and "already running" in (result.message or "")


def test_git_upgrade_keeps_stash_after_restore_conflict(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    (checkout / "src.txt").write_text("conflicting edit")
    _fake_uv(monkeypatch, tmp_path)
    result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert not result.performed and "preserved" in (result.message or "")
    assert _git(checkout, "stash", "list")
    marker = update._git_upgrade_marker(str(checkout))
    assert json.loads(marker.read_text())["phase"] == "restore"
    retry = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert not retry.performed and "manual restoration" in (retry.message or "")


def test_git_upgrade_rejects_stale_installed_entry(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    _fake_uv(monkeypatch, tmp_path, version="0.0.0")
    result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert not result.performed and "version check" in (result.message or "")
    assert update._git_upgrade_marker(str(checkout)).exists()


def test_git_upgrade_does_not_move_head_when_stash_fails(
    checkout: Path, isolated_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home
    (checkout / "new.txt").write_text("keep me")
    _git(checkout, "add", "-N", "new.txt")
    before = _git(checkout, "rev-parse", "HEAD")
    monkeypatch.setattr(update.shutil, "which", lambda _: "/usr/bin/tool")
    result = update.upgrade_git_install(update.INSTALL_KIND_LOCAL, str(checkout))
    assert not result.performed and "Stash failed" in (result.message or "")
    assert _git(checkout, "rev-parse", "HEAD") == before
    assert (checkout / "new.txt").read_text() == "keep me"


def test_git_check_fetch_failure_never_uses_stale_ref(checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _git(checkout, "remote", "set-url", "origin", "/missing/upstream")
    monkeypatch.setattr(update.shutil, "which", lambda _: "/usr/bin/git")
    with pytest.raises(RuntimeError, match="status is unknown"):
        update._fetch_git_version_info(update.InstallationInfo("1.2.3", update.INSTALL_KIND_LOCAL, None), str(checkout))
