"""Run with KLAUDE_PROCESS_BINARY=/path/to/klaude uv run pytest tests/blood/diagnostics/check.py."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import termios
import time
from pathlib import Path

import pytest
from tests.blood.process.fixture import Cli, isolated

PROMPT = "private-fixture-input"
ANSWER = "private-fixture-answer"
ERROR = "private-fixture-rejection"
RESUME_TOKEN = "private-fixture-resume-token"


@pytest.fixture(scope="module")
def binary() -> Path:
    return Path(os.environ["KLAUDE_PROCESS_BINARY"]).resolve(strict=True)


@pytest.mark.parametrize("runtime", ["python", "blood"])
def test_debug_before_command(tmp_path: Path, binary: Path, runtime: str) -> None:
    with isolated(tmp_path, binary if runtime == "blood" else None) as cli:
        assert cli.run("-d", "--version").stdout.startswith("klaude-code ")
        assert cli.run("--debug", "--help").stdout.startswith("Usage: klaude ")
        assert cli.json("-d", "ps") == {"sessions": []}
        assert cli.run("--debug", "--skill").stdout.startswith("# Driving klaude")
        non_tty = cli.run("-d", code=2)
        assert "interactive mode requires a TTY" in non_tty.stdout + non_tty.stderr
        assert not (cli.data / "logs").exists()


def read_until(fd: int, marker: str) -> bytes:
    data = bytearray()
    deadline = time.monotonic() + 10
    while marker.encode() not in data:
        assert select.select([fd], [], [], max(0, deadline - time.monotonic()))[0], (marker, data[-500:])
        chunk = os.read(fd, 65536)
        assert chunk, (marker, data[-500:])
        data.extend(chunk)
    return bytes(data)


def terminal(cli: Cli, flag: str, reply: str) -> tuple[int, bytes]:
    master, slave = os.openpty()
    try:
        termios.tcsetwinsize(slave, (30, 120))
        command = [*cli.cmd, *([flag] if flag else [])]
        env = {**cli.env, "TERM": "xterm-256color", "NO_COLOR": "1", "OSC7577_TOKEN": RESUME_TOKEN}
        with subprocess.Popen(command, env=env, cwd=cli.work, stdin=slave, stdout=slave, stderr=slave) as proc:
            try:
                opening = read_until(master, "Klaude Code")
                os.write(master, f"{PROMPT}\r".encode())
                read_until(master, reply)
                os.write(master, b"\x04\r")
                read_until(master, "\x1b[?1049l")
                assert proc.wait(timeout=8) == 0
                return proc.pid, opening
            finally:
                if proc.poll() is None:
                    proc.terminate()
    finally:
        os.close(master)
        os.close(slave)


@pytest.mark.parametrize("flag", ["", "-d", "--debug"])
def test_debug_logging(tmp_path: Path, binary: Path, flag: str) -> None:
    with isolated(tmp_path, binary) as cli:
        root = cli.data / "logs"
        if flag == "--debug":
            cli.model.rejection = ERROR
        else:
            cli.model.add(ANSWER)
        pid, opening = terminal(cli, flag, cli.model.rejection or ANSWER)
        if not flag:
            assert b"Debug log:" not in opening and not root.exists()
            return
        latest = root / "debug.log"
        assert latest.is_symlink()
        path = latest.readlink()
        assert re.fullmatch(rf"\d{{4}}-\d{{2}}-\d{{2}}/\d{{6}}-{pid}\.log", str(path.relative_to(root)))
        assert f"Debug log: {path}".encode() in opening
        assert root.stat().st_mode & 0o777 == path.parent.stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600
        raw = path.read_text()
        sensitive = ("only-local-test", "authorization", "bearer ", RESUME_TOKEN, PROMPT, ANSWER, ERROR)
        assert all(secret not in raw.lower() for secret in sensitive)
        rows = [json.loads(line) for line in raw.splitlines()]
        assert rows[0]["msg"] == "terminal.start" and rows[-1]["msg"] == "terminal.stop"
        assert all(row["level"] == "debug" for row in rows)
        assert any(row["target"] == "UI_EVENT" and row["msg"] == "submit" for row in rows)
        [start] = [row["fields"] for row in rows if row["msg"] == "request.start"]
        assert start["protocol"] == "openai" and start["retries"] == 0
        [result] = [row for row in rows if row["target"] == "RESPONSE"]
        fields = result["fields"]
        assert fields["request_id"] == start["request_id"] and fields["elapsed_ms"] >= 0
        if cli.model.rejection:
            assert result["msg"] == "request.error" and fields["status_code"] == 400
        else:
            assert result["msg"] == "request.complete"
            assert (fields["input_tokens"], fields["output_tokens"]) == (120, 24)
