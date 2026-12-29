"""Run with uv run --offline --no-sync pytest tests/blood/entry/compare_entry.py -q."""

from __future__ import annotations

import json
import os
import select
import shutil
import subprocess
import termios
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
import yaml
from tests.blood.diagnostics.check import read_until
from tests.blood.process.fixture import ROOT, Cli, isolated


@pytest.fixture(scope="module")
def binary() -> Iterator[Path]:
    with TemporaryDirectory(prefix="kentry-", dir="/tmp") as stage:
        yield Path(shutil.copy2(os.getenv("KLAUDE_PROCESS_BINARY", ROOT / "build/klaude"), Path(stage) / "klaude"))


@pytest.fixture
def pair(tmp_path: Path, binary: Path) -> Iterator[tuple[Cli, Cli]]:
    with isolated(tmp_path / "python", None) as python, isolated(tmp_path / "blood", binary) as blood:
        for cli in (python, blood):
            cli.env.update(EDITOR="/usr/bin/false", BROWSER="/usr/bin/false")
        yield python, blood


@pytest.mark.parametrize(
    ("args", "code"),
    [
        (["--model", "local", "ps", "--json"], 0),
        (["--vanilla", "-c", "--resume=missing", "ps", "--json"], 0),
        (["--model", "--", "ps", "--json"], 0),
        (["--resume", "missing", "-dv"], 0),
        (["--", "-dv"], 0),
        (["-dv", "--", "--unknown"], 0),
        (["--", "--help", "--bad"], 2),
        (["--model", "--help", "--skill"], 0),
        (["--skill", "--version"], 0),
        (["version", "-h"], 0),
        (["help", "ps"], 2),
        (["version", "--version"], 2),
        (["--help", "--bad"], 2),
        (["--bad", "--skill"], 2),
        (["--resume-by-id"], 2),
        (["--resume-by-id", "--skill"], 1),
        (["--resume-by-id", "--resume=missing"], 2),
        (["-r", "-"], 1),
        (["-r", "  "], 2),
        (["-r", "missing", "--continue"], 2),
        (["--resume=missing", "-r"], 2),
        (["-cdmlocal"], 2),
        (["--model=", "-r"], 2),
        (["models", "--json", "--"], 0),
        (["cost", "--recent", "1_0"], 0),
        (["cost", "--days", "--help"], 2),
        (["web", "--no-open", "--port", "bad", "--help"], 0),
        (["login", "nope", "--help"], 0),
        (["logout", "nope", "-h"], 0),
        (["config", "--help", "--bad"], 2),
        (["update", "--help", "--bad"], 2),
        (["upgrade", "--bad", "--help"], 2),
        (["run", "--help", "--model"], 2),
        (["ps", "--completions", "bash"], 2),
        (["ps", "--help-all"], 2),
        (["tasks", "--help", "--bad"], 2),
        (["tasks", "--help", "list", "--bad"], 0),
        (["tasks", "--", "list", "--help"], 0),
    ],
)
def test_entry(pair: tuple[Cli, Cli], args: list[str], code: int) -> None:
    expected, actual = (cli.run(*args, code=code) for cli in pair)
    left_error, right_error = (r.stderr.partition(" (Possible options:")[0].rstrip() for r in (expected, actual))
    assert left_error == right_error
    if expected.stdout.startswith("Usage:"):
        assert actual.stdout.partition(" [OPTIONS]")[0] == expected.stdout.partition(" [OPTIONS]")[0]
    elif expected.stdout.startswith("# Driving"):
        assert actual.stdout.splitlines()[0] == expected.stdout.splitlines()[0]
    elif expected.stdout.startswith("klaude-code "):
        assert actual.stdout.split()[:2] == expected.stdout.split()[:2]
    elif args[0] == "models":
        left, right = ([row["selector"] for row in json.loads(r.stdout)["models"]] for r in (expected, actual))
        assert left == right
    else:
        assert actual.stdout == expected.stdout


def save(cli: Cli, sid: str, **fields: object) -> Path:
    project = str(cli.work).strip("/").replace("/", "-")
    session = cli.data / "projects" / project / "sessions" / sid
    session.mkdir(parents=True)
    meta = {"id": sid, "work_dir": str(cli.work), "created_at": 1, "updated_at": 2, **fields}
    (session / "meta.json").write_text(json.dumps(meta))
    (session / "events.jsonl").touch()
    return session


def test_resume_resolves_only_root_history_before_tty_check(pair: tuple[Cli, Cli]) -> None:
    for cli in pair:
        save(cli, "aa1", name="saved")
        save(cli, "aa2", archived=True)
        save(cli, "aa3", parent_session_id="aa1")
    for target, code in [("AA", 2), ("saved", 2), ("aa2", 1), ("aa3", 1)]:
        ref, actual = (cli.run("--resume=", f"--resume-by-id={target}", code=code) for cli in pair)
        assert not ref.stderr and not actual.stderr
        assert actual.stdout == ref.stdout


@contextmanager
def terminal(cli: Cli, *args: str) -> Iterator[tuple[int, subprocess.Popen[bytes]]]:
    # Keep Python's welcome screen from scheduling a background update check.
    (cli.data / "update_state.json").write_text(json.dumps({"checked_at": time.time(), "update_available": False}))
    env = {**cli.env, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1", "LANG": "en_US.UTF-8"}
    master, slave = os.openpty()
    try:
        termios.tcsetwinsize(slave, (32, 120))
        with subprocess.Popen(
            [*cli.cmd, *args], cwd=cli.work, env=env, stdin=slave, stdout=slave, stderr=slave, start_new_session=True
        ) as proc:
            try:
                yield master, proc
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        proc.kill()
    finally:
        os.close(master)
        os.close(slave)


def exit_terminal(fd: int, proc: subprocess.Popen[bytes], keys: bytes, code: int = 0) -> None:
    os.write(fd, keys)
    end = time.monotonic() + 8
    # Keep draining terminal frames until the process unregisters and exits.
    while proc.poll() is None:
        assert time.monotonic() < end, "terminal did not exit"
        if select.select([fd], [], [], 0.05)[0]:
            os.read(fd, 65536)
    assert proc.returncode == code


@pytest.mark.parametrize(("args", "child"), [(["-c"], True), (["-r", "saved", "-mlocal"], False)])
def test_restored_model_reaches_local_provider(pair: tuple[Cli, Cli], args: list[str], child: bool) -> None:
    for cli in pair:
        session = save(cli, "a" * 32, name="saved", model_config_name="retired", model_name="CHILD")
        save(cli, "b" * 32, archived=True, updated_at=3)
        with terminal(cli, *args) as (fd, proc):
            read_until(fd, "❯")
            step = cli.model.add("entry-fixture-answer", child=child)
            os.write(fd, b"entry-fixture-question\r")
            read_until(fd, "entry-fixture-answer")
            assert "entry-fixture-question" in step.wait()
            locked = cli.run("-r", "saved", code=1)
            assert "already open" in locked.stdout and not locked.stderr
            exit_terminal(fd, proc, b"\x04\r")
        assert "entry-fixture-question" in (session / "events.jsonl").read_text()


@pytest.mark.parametrize("args", [["--model"], ["-m", "local local"], []])
def test_picker_does_not_block_ps(pair: tuple[Cli, Cli], args: list[str]) -> None:
    for cli in pair:
        config = cli.data / "klaude-config.yaml"
        if not args:
            config.write_text(config.read_text().replace("main_model: local\n", ""))
        with terminal(cli, *args) as (fd, proc):
            read_until(fd, "Switch Model")
            assert not list(cli.peers.glob("*.json"))
            assert cli.json("ps") == {"sessions": []}
            if args:
                exit_terminal(fd, proc, b"\x03")
            else:
                os.write(fd, b"\r")
                read_until(fd, "❯")
                assert yaml.safe_load(config.read_text())["main_model"] == "local@fixture"
                exit_terminal(fd, proc, b"\x04\r")
