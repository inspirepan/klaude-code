"""Isolated, offline CLI processes and a controllable streaming OpenAI endpoint."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Empty, Queue
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
CONFIG = """\
main_model: local
compact_model: local
fast_model: local
cache_warming: "off"
sub_agent_models:
  finder: child
provider_list:
  - provider_name: fixture
    protocol: openai
    api_key: only-local-test
    base_url: http://127.0.0.1:{port}/v1
    model_list:
      - model_name: local
        model_id: local
        context_limit: 64000
        max_tokens: 4096
      - model_name: child
        model_id: child
        context_limit: 64000
        max_tokens: 4096
"""


class Step:
    """Hold one request at the model boundary until the CLI checks finish."""

    def __init__(self, reply: str, prefix: str, **args: Any) -> None:
        self.prefix = prefix
        self.delta: dict[str, Any] = {"content": reply}
        if args:
            function = {"name": reply, "arguments": json.dumps(args)}
            self.delta = {"tool_calls": [{"index": 0, "id": f"call-{reply}", "type": "function", "function": function}]}
        self.model_id = ""
        self.messages: list[dict[str, Any]] = []
        self.arrived = threading.Event()
        self.release = threading.Event()

    def wait(self) -> str:
        assert self.arrived.wait(10), f"model never received request for {self.delta}"
        return json.dumps([m["content"] for m in self.messages if m["role"] == "user"], ensure_ascii=False)


class Model(ThreadingHTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.rejection = ""
        self.hints: list[str] = []
        self.steps: dict[str, Queue[Step]] = {"local": Queue(), "child": Queue()}
        self.script: list[Step] = []
        self.errors: list[str] = []

    def add(self, reply: str, *, child: bool = False, hold: bool = False, prefix: str = "", **args: Any) -> Step:
        step = Step(reply, prefix, **args)
        if not hold:
            step.release.set()
        self.script.append(step)
        self.steps["child" if child else "local"].put(step)
        return step


class Handler(BaseHTTPRequestHandler):
    server: Model

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        model = body.get("model")
        if (
            self.path != "/v1/chat/completions"
            or self.headers.get("Authorization") != "Bearer only-local-test"
            or model not in self.server.steps
        ):
            self.server.errors.append(f"unexpected endpoint or model: {self.path} {model}")
            self.send_error(400)
            return
        step = None
        # Suggestions reuse the active tools. Titles have no tools.
        suggestion = "[SUGGESTION MODE:" in str(body["messages"][-1])
        if suggestion or not body.get("tools"):
            self.server.hints.append("suggestion" if suggestion else "title")
        else:
            if self.server.rejection:
                error = {"message": self.server.rejection, "type": "invalid_request_error", "code": "invalid_prompt"}
                self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps({"error": error}).encode())
                return
            try:
                step = self.server.steps[model].get_nowait()
            except Empty:
                self.server.errors.append(f"extra {model} request: {str(body['messages'][-1])[:500]}")
                self.send_error(400)
                return
            step.model_id = model
            step.messages = body["messages"]
            step.arrived.set()

        def chunk(data: dict[str, Any], reason: str | None = None) -> bytes:
            event = {
                "id": "chatcmpl-local",
                "object": "chat.completion.chunk",
                "created": 1,
                "model": model,
                "choices": [{"index": 0, "delta": data, "finish_reason": reason}],
            }
            if reason:
                event["usage"] = {"prompt_tokens": 120, "completion_tokens": 24, "total_tokens": 144}
            return f"data: {json.dumps(event)}\n\n".encode()

        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(chunk({"role": "assistant"}))
            delta = {"content": "再检查一次后台任务" if suggestion else "“进程  |  回归”"}
            if step is not None:
                if step.prefix:
                    self.wfile.write(chunk({"content": step.prefix}))
                    # Keep streamed usage above the clients' 150 ms throughput threshold.
                    time.sleep(0.25)
                if not step.release.wait(60):
                    self.server.errors.append("timed out waiting for test")
                    return
                delta = step.delta
            reason = "tool_calls" if "tool_calls" in delta else "stop"
            self.wfile.write(chunk(delta) + chunk({}, reason) + b"data: [DONE]\n\n")


class Cli:
    def __init__(self, directory: Path, binary: Path | None, model: Model) -> None:
        self.model = model
        self.work = directory / "work"
        self.work.mkdir(parents=True)
        home = directory / "home"
        self.data = home / ".klaude"
        self.data.mkdir(parents=True)
        (self.data / "klaude-config.yaml").write_text(CONFIG.format(port=model.server_port))
        self.peers = self.data / "run/peers"
        self.workers: set[int] = set()
        digest = hashlib.sha256(str(home).encode()).hexdigest()[:12]
        self.sockets = Path(f"/tmp/klaude-{os.getuid()}-{digest}")
        assert not self.sockets.exists()
        self.env = {
            "HOME": str(home),
            "TMPDIR": str(directory),
            "PATH": "/usr/bin:/bin",
            "SHELL": "/bin/bash",
            "KLAUDE_ASSETS": str(ROOT / "src/klaude_code"),
            "_KLAUDE_STARTUP_UPGRADED": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "UV_OFFLINE": "1",
            "UV_PYTHON_DOWNLOADS": "never",
            "GIT_ALLOW_PROTOCOL": "file",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.cmd: list[str] = []
        if sys.platform == "darwin":
            profile = (
                '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
                f'(allow network-outbound (remote tcp "localhost:{model.server_port}"))'
            )
            self.cmd.extend(["/usr/bin/sandbox-exec", "-p", profile])
        if binary is not None:
            self.cmd.append(str(binary))
        else:
            uv = shutil.which("uv")
            assert uv
            self.cmd.extend([uv, "run", "--offline", "--no-sync", "--no-config", "--project", str(ROOT), "klaude"])

    def run(self, *args: str, code: int = 0, stdin: str = "") -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [*self.cmd, *args], cwd=self.work, env=self.env, input=stdin, text=True, capture_output=True, timeout=35
        )
        assert result.returncode == code, (args, result.returncode, result.stderr, result.stdout)
        return result

    def json(self, *args: str, code: int = 0, stdin: str = "") -> dict[str, Any]:
        result = self.run(*args, "--json", code=code, stdin=stdin)
        assert not result.stderr, result.stderr
        return json.loads(result.stdout)

    def owned(self, sid: str, *, parent: str | None = None) -> str:
        assert re.fullmatch("[0-9a-f]{32}", sid)
        [path] = (self.data / "projects").glob(f"*/sessions/{sid}/meta.json")
        meta = json.loads(path.read_text())
        assert meta["id"] == sid and meta["work_dir"] == str(self.work) and meta.get("parent_session_id") == parent
        if not parent:
            assert (self.data / f"run/spawn/{sid}.log").is_file()
            for record in self.records():
                if any(peer["session_id"] == sid for peer in record["sessions"]):
                    self.workers.add(record["pid"])
        return sid

    def start(self, *args: str) -> str:
        return self.owned(self.json("run", "process-test", "--name", "demo", "--group", "batch", *args)["session_id"])

    def until(self, sid: str, ready: Callable[[dict[str, Any]], bool]) -> dict[str, Any]:
        deadline = time.monotonic() + 8
        while True:
            row = self.json("brief", sid)
            if ready(row):
                return row
            assert time.monotonic() < deadline, row
            time.sleep(0.05)

    def follow(self, sid: str, step: Step) -> str:
        with subprocess.Popen(
            [*self.cmd, "output", sid, "--follow"],
            cwd=self.work,
            env=self.env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as proc:
            try:
                assert proc.stdout is not None
                assert select.select([proc.stdout], [], [], 8)[0], "no live CLI output"
                prefix = os.read(proc.stdout.fileno(), 4096)
                assert prefix == step.prefix.encode(), prefix
                step.release.set()
                rest, err = proc.communicate(timeout=10)
                assert proc.returncode == 0, err
                return (prefix + rest).decode()
            finally:
                if proc.poll() is None:
                    proc.kill()

    def records(self) -> Iterator[dict[str, Any]]:
        for path in self.peers.glob("*.json"):
            with contextlib.suppress(FileNotFoundError):
                record = json.loads(path.read_text())
                assert record["pid"] > 1 and Path(record["socket_path"]).parent == self.sockets
                assert all(peer["work_dir"] == str(self.work) for peer in record["sessions"])
                yield record

    def offline(self) -> None:
        # Python unregisters before it finishes shutting down the runtime.
        deadline = time.monotonic() + 10
        while self.workers or any(self.peers.glob("*.json")):
            for pid in self.workers.copy():
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    self.workers.remove(pid)
            assert time.monotonic() < deadline, f"workers still running: {self.workers}"
            time.sleep(0.025)

    def cleanup(self) -> None:
        for record in self.records():
            with contextlib.suppress(ProcessLookupError):
                pid = record["pid"]
                command = subprocess.run(
                    ["/bin/ps", "-ww", "-p", str(pid), "-o", "command="],
                    env=self.env,
                    capture_output=True,
                    text=True,
                    timeout=5,
                ).stdout
                if str(self.data / "run/spawn") + "/" in command and (
                    "__worker" in command or "klaude_code.cli.process_worker" in command
                ):
                    self.workers.add(pid)
                    os.kill(pid, signal.SIGTERM)
        for step in self.model.script:
            step.release.set()
        self.offline()
        if self.sockets.exists():
            self.sockets.rmdir()


@contextlib.contextmanager
def terminal(cli: Cli, sid: str) -> Iterator[tuple[int, bytearray]]:
    master, slave = os.openpty()
    termios.tcsetwinsize(slave, (44, 135))
    env = {**cli.env, "TERM": "xterm-256color", "PROMPT_TOOLKIT_NO_CPR": "1", "LANG": "en_US.UTF-8"}
    proc = subprocess.Popen(
        [*cli.cmd, "--resume", sid],
        env=env,
        cwd=cli.work,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    screen = bytearray()

    def read_screen() -> None:
        with contextlib.suppress(OSError):
            while proc.poll() is None:
                if select.select([master], [], [], 0.1)[0]:
                    chunk = os.read(master, 65536)
                    if not chunk:
                        break
                    if b"\033[6n" in chunk:
                        os.write(master, b"\033[31;1R")
                    screen.extend(chunk)

    reader = threading.Thread(target=read_screen)
    reader.start()
    try:
        deadline = time.monotonic() + 10
        while not any(s["session_id"] == sid for r in cli.records() for s in r["sessions"]):
            assert time.monotonic() < deadline and proc.poll() is None, screen[-1000:]
            time.sleep(0.03)
        yield master, screen
    finally:
        for step in cli.model.script:
            step.release.set()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        reader.join()
        os.close(master)


def question(text: str) -> list[dict[str, object]]:
    options = [{"label": "Red", "description": "Warm"}, {"label": "Blue", "description": "Cool"}]
    return [{"header": "Choice", "question": text, "options": options, "multiSelect": False}]


def add_shell(cli: Cli) -> None:
    cli.model.add(
        "Bash",
        command=r"printf '甲乙abc\n'; while test ! -f finish; do sleep 0.05; done; printf 'done\n'",
        description="held shell",
        run_in_background=True,
        timeout_ms=45000,
    )


@contextlib.contextmanager
def isolated(directory: Path, binary: Path | None) -> Iterator[Cli]:
    with Model() as model:
        cli = Cli(directory.resolve(), binary, model)
        thread = threading.Thread(target=model.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield cli
            assert not model.errors, model.errors
            assert all(s.arrived.is_set() for s in model.script), "incomplete model script"
        except BaseException:
            for log in (cli.data / "run/spawn").glob("*.log"):
                if log.stat().st_size:
                    print(log.read_text(errors="replace")[-1500:])
            if model.errors:
                print(model.errors)
            raise
        finally:
            try:
                cli.cleanup()
            finally:
                model.shutdown()
                thread.join()
