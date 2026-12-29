"""Exercise shared OAuth and AWS profile resolution in isolated native workers."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import select
import shutil
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
import yaml
from tests.blood.llm import process as provider
from tests.blood.process.fixture import ROOT, Cli, Handler, isolated

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="fixed hosts require the local-only macOS sandbox")
tls_fixture = provider.tls_fixture

type Row = dict[str, Any]


class Acp:
    def __init__(self, cli: Cli):
        self.cli = cli
        self.seq = 0
        self.buf = b""
        self.frames: list[Row] = []
        self.proc = subprocess.Popen(
            [*cli.cmd, "acp"],
            cwd=cli.work,
            env=cli.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
        )
        try:
            info = {"name": "fixture", "version": "1"}
            self.call(
                "initialize", protocolVersion=2, info=info, capabilities={}, clientInfo=info, clientCapabilities={}
            )
        except Exception:
            self.stop()
            raise

    def send(self, method: str, *, request: bool = True, **data: Any) -> int:
        self.seq += 1
        row: Row = {"jsonrpc": "2.0", "method": method, "params": data}
        if request:
            row["id"] = self.seq
        assert self.proc.stdin
        self.proc.stdin.write((json.dumps(row) + "\n").encode())
        return self.seq

    def wait(self, predicate: Callable[[Row], bool], label: str, timeout: float = 2.0) -> Row:
        assert self.proc.stdout
        stop = time.monotonic() + timeout
        while True:
            for row in self.frames:
                if predicate(row):
                    return row
            remaining = stop - time.monotonic()
            if remaining < 0 or not select.select([self.proc.stdout], [], [], remaining)[0]:
                raise AssertionError("timeout " + label)
            chunk = os.read(self.proc.stdout.fileno(), 65536)
            assert chunk, "early EOF"
            self.buf += chunk
            while b"\n" in self.buf:
                msg, self.buf = self.buf.split(b"\n", 1)
                self.frames.append(json.loads(msg))

    def call(self, method: str, **data: Any) -> Row:
        event = self.send(method, **data)
        reply = self.wait(lambda f: f.get("id") == event, method)
        assert "error" not in reply, reply.get("error", {}).get("code")
        return reply["result"]

    def session(self) -> str:
        return self.call("session/new", cwd=str(self.cli.work), mcpServers=[])["sessionId"]

    def prompt(self, sid: str) -> None:
        self.call("session/prompt", sessionId=sid, prompt=[{"type": "text", "text": "offline auth"}])

    def idle(self, sid: str, reason: str) -> None:
        self.wait(
            lambda f: f.get("params", {}).get("sessionId") == sid
            and f["params"].get("update", {}).get("stopReason") == reason,
            reason,
        )

    def backup(self) -> str:
        sid = self.session()
        self.call("session/set_config_option", sessionId=sid, configId="model", type="id", value="backup@secondary")
        return sid

    def cancel(self, sid: str) -> None:
        self.send("session/cancel", request=False, sessionId=sid)
        self.idle(sid, "cancelled")

    def stop(self) -> None:
        assert self.proc.stdin
        self.proc.stdin.close()
        try:
            assert self.proc.wait(timeout=2) == 0
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=3)
            raise


class Refresh:
    def __init__(self) -> None:
        self.received = threading.Event()
        self.allow = threading.Event()
        self.done = threading.Event()
        self.calls = 0
        self.reject = False

    def __call__(self, handler: Handler) -> None:
        values = parse_qs(handler.rfile.read(int(handler.headers["Content-Length"])).decode())
        valid = values == {
            "client_id": ["oaiapp_issued"],
            "grant_type": ["refresh_token"],
            "refresh_token": ["temporary-refresh"],
            "resource": ["https://api.openai.com/v1"],
        }
        self.calls += 1
        if valid:
            self.received.set()
        if not self.allow.wait(8) or not valid:
            handler.send_error(400)
            return
        if self.reject:
            data = {"error": "invalid_grant", "message": "sensitive-temporary-refresh"}
        else:
            data = {
                "access_token": provider.TOKEN,
                "refresh_token": "rotated-once",
                "expires_in": 3600,
                "scope": "chatgpt.tokens.use.direct",
            }
        body = json.dumps(data).encode()
        handler.send_response(400 if self.reject else 200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Connection", "close")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
        self.done.set()


class Worker:
    def __init__(self, cli: Cli, cert: Path, tls: ssl.SSLContext):
        provider.configure(cli, "chatgpt_oauth", "normal", cert)
        cli.env["CURL_CA_BUNDLE"] = str(cert)
        self.auth = cli.data / "klaude-auth.json"
        data = json.loads(self.auth.read_text())
        data["chatgpt"]["expires_at"] = int(time.time()) - 600
        data["chatgpt"]["access_token"] = "expired-token"
        self.auth.write_text(json.dumps(data))
        self.lock = self.auth.with_suffix(".lock")
        self.refresh = Refresh()
        self.mock = provider.Mock(cli, "chatgpt_oauth", "normal", tls, oauth=self.refresh)
        self.cli = cli
        self.tls = tls

    def rotated(self) -> None:
        state = json.loads(self.auth.read_text())["chatgpt"]
        assert state["access_token"] == provider.TOKEN and state["refresh_token"] == "rotated-once"
        assert self.auth.stat().st_mode & 0o777 == 0o600
        assert self.refresh.calls == 1

    @contextlib.contextmanager
    def acp(self) -> Iterator[Acp]:
        api = Acp(self.cli)
        try:
            yield api
        finally:
            api.stop()
        assert api.proc.stderr
        logs = json.dumps(api.frames).encode() + api.proc.stderr.read()
        for file in (self.cli.data / "projects").rglob("*.json*"):
            logs += file.read_bytes()
        for secret in [provider.TOKEN, "temporary-refresh", "rotated-once", "expired-token"]:
            assert secret.encode() not in logs
        assert not self.mock.errors


@pytest.fixture
def native(tmp_path: Path) -> Path:
    source = Path(os.getenv("KLAUDE_PROCESS_BINARY", ROOT / "build/klaude"))
    return Path(shutil.copy(source, tmp_path / "klaude"))


@pytest.fixture
def worker(tmp_path: Path, native: Path, tls_fixture: tuple[Path, ssl.SSLContext]) -> Iterator[Worker]:
    with isolated(tmp_path / "worker", native) as cli:
        w = Worker(cli, *tls_fixture)
        try:
            yield w
        finally:
            w.refresh.allow.set()


def bedrock(cli: Cli, cert: Path, tls: ssl.SSLContext) -> provider.Mock:
    provider.configure(cli, "bedrock", "normal", cert)
    account = cli.data / "klaude-config.yaml"
    config = yaml.safe_load(account.read_text())
    primary = config["provider_list"][0]
    for key in ("aws_access_key", "aws_secret_key", "aws_session_token"):
        del primary[key]
    primary["aws_profile"] = "smoke"
    account.write_text(yaml.safe_dump(config))
    home = cli.data.parent
    aws = home / "aws"
    aws.write_text(
        "#!/bin/sh\n"
        'echo "$$ $*" >> "$HOME/calls"\n'
        'if test "$4" = "other" || test "$AWS_REGION" = us-west-2; then exit 1; fi\n'
        'while test ! -f "$HOME/allow"; do /bin/sleep 0.05; done\n'
        'if test -f "$HOME/reject"; then /bin/cat "$HOME/fixture" >&2; exit 1; fi\n'
        '/bin/cat "$HOME/fixture"\n'
    )
    aws.chmod(0o700)
    (home / "fixture").write_text(
        json.dumps(
            {
                "Version": 1,
                "AccessKeyId": "temporary-access",
                "SecretAccessKey": provider.TOKEN,
                "SessionToken": "temporary-session",
                "Expiration": "2100-05-10T00:00:00Z",
            }
        )
    )
    profile = home / "config"
    # The old SDK receives the configured test process. Blood only invokes 'aws configure'.
    profile.write_text(f'[profile smoke]\ncredential_process = "{aws}" from-config\n')
    cli.env.update(
        AWS_CONFIG_FILE=str(profile),
        AWS_SHARED_CREDENTIALS_FILE=str(home / "credentials"),
        ANTHROPIC_BEDROCK_BASE_URL=f"http://127.0.0.1:{cli.model.server_port}",
        PATH=f"{home}:/usr/bin:/bin",
    )
    return provider.Mock(cli, "bedrock", "normal", tls)


def test_bedrock_process_identity(tmp_path: Path, native: Path, tls_fixture: tuple[Path, ssl.SSLContext]) -> None:
    paths = []
    for name, binary in [("python", None), ("native", native)]:
        with isolated(tmp_path / name, binary) as cli:
            mock = bedrock(cli, *tls_fixture)
            home = cli.data.parent
            (home / "allow").touch()
            sid = cli.start()
            cli.offline()
            result = cli.json("brief", sid)
            assert result["output"] == provider.LEAD + provider.TAIL
            assert result["status"]["last_turn"]["result"] == "succeeded"
            calls = (home / "calls").read_text().splitlines()
            assert calls and all(("from-config" in call) == (binary is None) for call in calls)
            assert not mock.errors and len(mock.requests) == 1
            provider.events(cli, sid)
            paths.append(mock.paths)
    assert paths[0] == paths[1]


def test_bedrock_refresh_near_expiry(tmp_path: Path, native: Path, tls_fixture: tuple[Path, ssl.SSLContext]) -> None:
    with isolated(tmp_path / "worker", native) as cli:
        mock = bedrock(cli, *tls_fixture)
        home = cli.data.parent
        (home / "allow").touch()
        response = home / "fixture"
        credentials = json.loads(response.read_text())
        credentials["Expiration"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 45))
        response.write_text(json.dumps(credentials))
        api = Acp(cli)
        try:
            for attempt, reason in enumerate(("end_turn", "error", "end_turn"), 1):
                if attempt == 2:
                    (home / "reject").touch()
                if attempt == 3:
                    (home / "reject").rename(home / "accepted")
                sid = api.session()
                api.prompt(sid)
                api.idle(sid, reason)
                assert len((home / "calls").read_text().splitlines()) == attempt
            assert len(mock.paths) == 2 and not mock.errors
        finally:
            api.stop()


@pytest.mark.parametrize("change", [{"aws_profile": "other"}, {"aws_region": "us-west-2"}])
def test_bedrock_profile_scope(
    tmp_path: Path, native: Path, tls_fixture: tuple[Path, ssl.SSLContext], change: dict[str, str]
) -> None:
    with isolated(tmp_path / "worker", native) as cli:
        mock = bedrock(cli, *tls_fixture)
        home = cli.data.parent
        with (home / "config").open("a") as f:
            f.write("[profile other]\nsso_session = other\n")
        path = cli.data / "klaude-config.yaml"
        config = yaml.safe_load(path.read_text())
        providers = config["provider_list"]
        extra = {**providers[0], **change, "provider_name": "other"}
        extra["model_list"] = [{**providers[0]["model_list"][0], "model_name": "extra"}]
        providers.append(extra)
        path.write_text(yaml.safe_dump(config))
        api = Acp(cli)
        try:
            blocked, other = api.session(), api.session()
            api.call("session/set_config_option", sessionId=other, configId="model", type="id", value="extra@other")
            api.prompt(blocked)
            api.prompt(other)
            api.idle(other, "error")
            assert not mock.paths
            (home / "allow").touch()
            api.idle(blocked, "end_turn")
            cached = api.session()
            api.prompt(cached)
            api.idle(cached, "end_turn")
            assert len(mock.paths) == 2 and not mock.errors
            assert len((home / "calls").read_text().splitlines()) == 2
        finally:
            api.stop()


@pytest.mark.parametrize("action", ["cancel", "reject", "eof"])
def test_bedrock_profile_wait(
    tmp_path: Path, native: Path, tls_fixture: tuple[Path, ssl.SSLContext], action: str
) -> None:
    with isolated(tmp_path / "worker", native) as cli:
        mock = bedrock(cli, *tls_fixture)
        home = cli.data.parent
        api = Acp(cli)
        try:
            a, b, c = api.session(), api.backup(), api.session()
            api.prompt(a)
            api.prompt(c)
            api.prompt(b)
            api.idle(b, "end_turn")
            assert mock.paths == ["/side/chat/completions"]
            [invocation] = (home / "calls").read_text().splitlines()
            pid = int(invocation.split()[0])
            assert "configure export-credentials --profile smoke" in invocation
            if action == "reject":
                (home / "reject").touch()
            else:
                api.cancel(a)
            if action == "eof":
                api.cancel(c)
            else:
                (home / "allow").touch()
                if action == "reject":
                    api.idle(a, "error")
                    api.idle(c, "error")
                    assert "AWS CLI" in json.dumps(api.frames)
                    assert len(mock.paths) == 1
                else:
                    api.idle(c, "end_turn")
                    assert len(mock.paths) == 2
        finally:
            api.stop()
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)
        assert not mock.errors and len((home / "calls").read_text().splitlines()) == 1
        assert api.proc.stderr
        logs = json.dumps(api.frames).encode() + api.proc.stderr.read()
        for f in (cli.data / "projects").rglob("*.json*"):
            logs += f.read_bytes()
        for secret in [provider.TOKEN, "temporary-access", "temporary-session"]:
            assert secret.encode() not in logs
        assert not (cli.data / "klaude-auth.json").exists()


@pytest.mark.parametrize("action", ["cancel", "eof", "external", "logout"])
def test_wait_lock(worker: Worker, action: str) -> None:
    with worker.lock.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with worker.acp() as api:
            a = api.session()
            b = api.backup()
            api.prompt(a)
            time.sleep(0.18)
            api.prompt(b)
            api.idle(b, "end_turn")
            if action == "cancel":
                api.cancel(a)
                fcntl.flock(lock, fcntl.LOCK_UN)
                other = api.backup()
                api.prompt(other)
                api.idle(other, "end_turn")
            if action == "external":
                data = json.loads(worker.auth.read_text())
                data["chatgpt"].update(
                    access_token=provider.TOKEN, refresh_token="rotated-once", expires_at=int(time.time()) + 3600
                )
                worker.auth.write_text(json.dumps(data))
                fcntl.flock(lock, fcntl.LOCK_UN)
                api.idle(a, "end_turn")
            if action == "logout":
                worker.auth.write_text("{}")
                fcntl.flock(lock, fcntl.LOCK_UN)
                api.idle(a, "error")
                assert "ChatGPT authentication required" in json.dumps(api.frames)
            expected = ["/side/chat/completions"] * (2 if action == "cancel" else 1)
            assert worker.mock.paths == expected + (["/v1/responses"] if action == "external" else [])
    assert worker.refresh.calls == 0


@pytest.mark.parametrize("action", ["cancel", "eof", "reject", "all_cancelled"])
def test_wait_response(worker: Worker, action: str) -> None:
    worker.refresh.reject = action == "reject"
    with worker.acp() as api:
        a = api.session()
        b = api.backup()
        c = api.session()
        api.prompt(a)
        assert worker.refresh.received.wait(2)
        api.prompt(c)
        api.prompt(b)
        api.idle(b, "end_turn")
        if action == "eof":
            curl = int(subprocess.check_output(["pgrep", "-P", str(api.proc.pid), "curl"], text=True))
        else:
            curl = 0
        if action != "reject":
            api.cancel(a)
        if action in ("eof", "all_cancelled"):
            api.cancel(c)
        if action != "eof":
            worker.refresh.allow.set()
            assert worker.refresh.done.wait(2)
            if action == "all_cancelled":
                deadline = time.monotonic() + 2
                while "rotated-once" not in worker.auth.read_text():
                    assert time.monotonic() < deadline
                    time.sleep(0.01)
                worker.rotated()
            elif action == "reject":
                api.idle(a, "error")
                api.idle(c, "error")
                assert "invalid_grant" in json.dumps(api.frames)
            else:
                api.idle(c, "end_turn")
                worker.rotated()
            assert worker.refresh.calls == 1
        assert worker.mock.paths == ["/side/chat/completions"] + (["/v1/responses"] if action == "cancel" else [])
    with worker.lock.open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    if action == "eof":
        assert not worker.refresh.done.is_set()
        with pytest.raises(ProcessLookupError):
            os.kill(curl, 0)


def test_exit_finishes_a_pending_rotation(worker: Worker) -> None:
    with worker.acp() as api:
        sid = api.session()
        api.prompt(sid)
        assert worker.refresh.received.wait(2)
        api.cancel(sid)
        assert api.proc.stdin
        api.proc.stdin.close()
        worker.refresh.allow.set()
    worker.rotated()
    assert not worker.mock.paths


def test_title_does_not_block_interrupt(worker: Worker) -> None:
    cli = worker.cli
    config = cli.data / "klaude-config.yaml"
    data = yaml.safe_load(config.read_text())
    data.update(main_model="backup", fast_model="local")
    config.write_text(yaml.safe_dump(data, sort_keys=False))
    mock = provider.Mock(cli, "chatgpt_oauth", "cancel", worker.tls, oauth=worker.refresh)
    sid = cli.start()
    try:
        assert mock.visible.wait(3)
        assert worker.refresh.received.wait(3)
        result = subprocess.run([*cli.cmd, "interrupt", sid], cwd=cli.work, env=cli.env, timeout=2, capture_output=True)
        assert result.returncode == 0
        cli.offline()
        assert worker.refresh.calls == 1 and mock.paths == ["/side/chat/completions"]
        assert not worker.refresh.done.is_set()
    finally:
        mock.release.set()
