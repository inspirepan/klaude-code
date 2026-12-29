# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
"""Exercise the native auth and config modules against an isolated loopback OAuth server."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import hmac
import http.client
import json
import os
import pty
import select
import socket
import ssl
import subprocess
import tempfile
import termios
import threading
import time
import unittest
import uuid
from email.message import Message
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[3]
SCOPE = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
RESOURCE = "https://api.openai.com/v1"
SECRET = "fixture-sensitive-marker"
CHATGPT = "astra@chatgpt"


def build(stage: Path) -> Path:
    binary = stage / "auth-probe"
    subprocess.run(
        [
            ROOT / "scripts/blood-module",
            "--release",
            "--driver",
            Path(__file__).with_name("probe.blood"),
            binary,
            "auth",
            "config",
            "net",
            "llm",
        ],
        check=True,
        timeout=180,
    )
    return binary


def tls_context(stage: Path) -> ssl.SSLContext:
    config = stage / "certificate.conf"
    config.write_text(
        "[req]\nprompt=no\ndistinguished_name=subject\nx509_extensions=extensions\n"
        "[subject]\nCN=127.0.0.1\n[extensions]\nsubjectAltName=IP:127.0.0.1\nbasicConstraints=CA:TRUE\n"
    )
    key = stage / "test-key.pem"
    cert = stage / "certificate.pem"
    subprocess.run(
        [
            "/usr/bin/openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-days",
            "1",
            "-config",
            config,
            "-keyout",
            key,
            "-out",
            cert,
        ],
        env={"HOME": str(stage), "PATH": "/usr/bin:/bin"},
        check=True,
        capture_output=True,
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


def available_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class FixtureServer(ThreadingHTTPServer):
    requests: list[dict[str, list[str]]]
    called: threading.Event
    release: threading.Event
    reply: tuple[int, object]
    received: tuple[str, Message, bytes]


class QuietHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    @property
    def fixture(self) -> FixtureServer:
        assert isinstance(self.server, FixtureServer)
        return self.server


class TokenHandler(QuietHandler):
    def do_POST(self) -> None:
        assert self.path == "/token"
        assert self.headers.get_content_type() == "application/x-www-form-urlencoded"
        form = parse_qs(self.rfile.read(int(self.headers["Content-Length"])).decode())
        self.fixture.requests.append(form)
        self.fixture.called.set()
        self.fixture.release.wait(12)
        status, data = self.fixture.reply
        if not status:
            self.connection.close()
            return
        payload = data if isinstance(data, bytes) else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-type", "application/json")
        self.send_header("Content-length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class ModelHandler(QuietHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.fixture.received = self.path, self.headers, body
        self.send_response(200)
        self.end_headers()


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.stage = Path(cls.enterClassContext(tempfile.TemporaryDirectory(prefix="klaude-auth-")))
        cls.binary = build(cls.stage)
        cls.server = FixtureServer(("127.0.0.1", 0), TokenHandler)
        cls.server.socket = tls_context(cls.stage).wrap_socket(cls.server.socket, server_side=True)
        cls.model_server = FixtureServer(("127.0.0.1", 0), ModelHandler)
        for server in (cls.server, cls.model_server):
            threading.Thread(target=server.serve_forever, daemon=True).start()
            cls.addClassCleanup(server.server_close)
            cls.addClassCleanup(server.shutdown)

    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory(dir=self.stage)))
        self.path = self.home / ".klaude" / "klaude-auth.json"
        self.callback_port = available_port()
        self.server.requests = []
        self.server.called = threading.Event()
        self.server.release = threading.Event()
        self.server.release.set()
        self.server.reply = (200, {"access_token": SECRET + "-new", "expires_in": 3600})
        self.env = {
            "HOME": str(self.home),
            "PATH": "/usr/bin:/bin",
            "NO_PROXY": "*",
            "KLAUDE_ASSETS": str(ROOT / "src/klaude_code"),
            "CURL_CA_BUNDLE": str(self.stage / "certificate.pem"),
            "TEST_MODEL_PORT": str(self.model_server.server_port),
            "TEST_AUTH_PORT": str(self.server.server_port),
            "TEST_CALLBACK_PORT": str(self.callback_port),
        }

    def launch(self, *args: str, tty: int = subprocess.PIPE) -> subprocess.Popen[bytes]:
        child = subprocess.Popen([self.binary, *args], stdin=tty, stdout=tty, stderr=tty, env=self.env)

        def cleanup() -> None:
            if child.poll() is None:
                child.kill()
                child.wait()

        self.addCleanup(cleanup)
        return child

    def finish(self, child: subprocess.Popen[bytes], payload: str = "", status: int = 0) -> str:
        out, err = child.communicate(payload.encode() if payload else None, timeout=18)
        output = (out + err).decode()
        self.assertFalse(SECRET in output, "Credential leaked to the console")
        self.assertEqual(child.returncode, status, output)
        return output

    def check(self, selector: str, status: int = 0, **expected: str) -> str:
        return self.finish(self.launch("check"), json.dumps({"selector": selector, "expected": expected}), status)

    def store(self) -> dict:
        return json.loads(self.path.read_text())

    def expired(self) -> None:
        self.path.parent.mkdir(mode=0o700, exist_ok=True)
        state = {
            "access_token": SECRET + "-old",
            "refresh_token": SECRET + "-refresh+&=",
            "scopes": SCOPE.split(),
            "id_token": SECRET + "-id",
            "client_id": "oaiapp_issued",
            "expires_at": int(time.time()) + 240,
        }
        self.path.write_text(json.dumps({"chatgpt": state, "unrelated": True}))
        self.path.chmod(0o600)

    def callback(self, path: str) -> tuple[int, str]:
        deadline = time.monotonic() + 8
        while True:
            conn = http.client.HTTPConnection("127.0.0.1", self.callback_port, timeout=6)
            try:
                conn.request("GET", path)
                response = conn.getresponse()
                self.assertFalse(SECRET.encode() in response.read())
                return response.status, response.getheader("Location", "")
            except ConnectionRefusedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.03)
            finally:
                conn.close()

    def authorize(self) -> tuple[subprocess.Popen[bytes], dict[str, list[str]]]:
        child = self.launch("login", "chatgpt")
        status, location = self.callback("/auth/start")
        self.assertEqual(status, 302)
        url = urlsplit(location)
        self.assertEqual((url.scheme, url.netloc, url.path), ("https", "auth.openai.com", "/api/accounts/authorize"))
        return child, parse_qs(url.query)

    def test_registration_exchange_and_logout(self) -> None:
        self.env["SSLKEYLOGFILE"] = str(self.home / "tls-keys")
        self.server.reply = (
            200,
            {"access_token": SECRET + "-new", "refresh_token": SECRET + "-refresh", "scope": SCOPE},
        )
        child, params = self.authorize()
        device = self.store()["chatgpt_device_id"]
        self.assertEqual(uuid.UUID(device).version, 4)
        self.assertEqual(params["ext_agent_host_id"], ["urn:uuid:" + device])
        self.assertEqual(params["client_id"], ["dynamic_agent_client"])
        self.assertEqual(params["scope"], [SCOPE])
        self.assertEqual(params["resource"], [RESOURCE])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertNotEqual(params["nonce"], params["state"])
        with socket.create_connection(("127.0.0.1", self.callback_port), timeout=3):
            self.assertEqual(self.callback("/favicon.ico")[0], 404)
        query = "state=" + params["state"][0] + "&client_id=oaiapp_issued&code=" + SECRET + "%2B%26"
        self.assertEqual(self.callback("/auth/callback?" + query)[0], 200)
        self.assertIn("Login successful!", self.finish(child))
        self.assertFalse((self.home / "tls-keys").exists())
        (body,) = self.server.requests
        self.assertEqual(body["grant_type"], ["authorization_code"])
        self.assertEqual(body["client_id"], ["oaiapp_issued"])
        self.assertTrue(body["code"] == [SECRET + "+&"])
        self.assertEqual(body["redirect_uri"], params["redirect_uri"])
        digest = hashlib.sha256(body["code_verifier"][0].encode()).digest()
        self.assertEqual(base64.urlsafe_b64encode(digest).decode().rstrip("="), params["code_challenge"][0])
        self.check(CHATGPT, api_key=SECRET + "-new", base_url=RESOURCE)
        self.assertIn("already signed in", self.finish(self.launch("login", "chatgpt"), "n\n"))
        self.assertEqual(len(self.server.requests), 1)
        self.finish(self.launch("logout", "chatgpt"), "y\n")
        self.assertEqual(self.store(), {"chatgpt_device_id": device})
        self.check(CHATGPT, status=1)

    def test_callback_failures_keep_prior_fields(self) -> None:
        self.expired()
        for case in ("state=wrong&code=abc&client_id=x", "state={state}&code=x", "error=" + SECRET, ""):
            child, params = self.authorize()
            status, _ = self.callback("/auth/callback?" + case.format(state=params["state"][0]))
            self.assertEqual(status, 400)
            self.assertIn("Login failed", self.finish(child, status=1))
            self.assertTrue(self.store()["chatgpt"]["access_token"] == SECRET + "-old")
        self.assertEqual(len(self.server.requests), 0)

    def test_loopback_timeout_and_port_in_use(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", self.callback_port))
            sock.listen()
            self.assertIn("is in use", self.finish(self.launch("login", "chatgpt"), status=1))
        child, _ = self.authorize()
        self.assertIn("No authorization code", self.finish(child, status=1))
        self.assertEqual(len(self.server.requests), 0)

    def refreshing(self) -> subprocess.Popen[bytes]:
        child = self.launch("check")
        assert child.stdin is not None
        child.stdin.write(json.dumps({"selector": CHATGPT, "expected": {"api_key": SECRET + "-new"}}).encode())
        child.stdin.close()
        child.stdin = None
        return child

    def test_parallel_refresh_is_serialized_and_uses_stdin(self) -> None:
        self.expired()
        self.server.release.clear()
        children = [self.refreshing() for _ in range(8)]
        try:
            self.assertTrue(self.server.called.wait(8))
            curl_found = False
            for child in children:
                result = subprocess.run(["/usr/bin/pgrep", "-P", str(child.pid)], capture_output=True, check=False)
                for pid in result.stdout.split():
                    args = subprocess.check_output(["/bin/ps", "-p", pid, "-o", "command="])
                    if b"curl" in args:
                        curl_found = True
                        self.assertFalse(SECRET.encode() in args)
                        self.assertIn(b"--data-binary @-", args)
            self.assertTrue(curl_found)
        finally:
            self.server.release.set()
        for child in children:
            self.finish(child)
        (body,) = self.server.requests
        self.assertEqual(body["grant_type"], ["refresh_token"])
        self.assertEqual(body["client_id"], ["oaiapp_issued"])
        self.assertEqual(body["resource"], [RESOURCE])
        self.assertTrue(body["refresh_token"] == [SECRET + "-refresh+&="])
        state = self.store()["chatgpt"]
        self.assertTrue(state["refresh_token"] == SECRET + "-refresh+&=")
        self.assertTrue(state["id_token"] == SECRET + "-id")
        self.assertEqual(state["scopes"], SCOPE.split())
        self.assertGreater(state["expires_at"], time.time() + 3500)

    def test_request_uses_refreshed_bearer_only(self) -> None:
        self.expired()
        self.server.reply = (200, {"access_token": SECRET + "-new", "refresh_token": SECRET + "-rotated"})
        self.finish(self.launch("send"), json.dumps({"selector": CHATGPT}))
        path, headers, body = self.model_server.received
        self.assertEqual(path, "/v1/responses")
        self.assertTrue(headers.get_all("Authorization") == ["Bearer " + SECRET + "-new"])
        self.assertFalse(SECRET.encode() in body)
        self.assertTrue(self.store()["chatgpt"]["refresh_token"] == SECRET + "-rotated")

    def test_bedrock_libcurl_signature(self) -> None:
        self.path.parent.mkdir(mode=0o700)
        self.path.with_name("klaude-config.yaml").write_text(
            "provider_list:\n  - provider_name: aws-bedrock\n    aws_session_token: ${AWS_SESSION_TOKEN}\n"
        )
        self.env.update(
            AWS_ACCESS_KEY_ID="fixture-access",
            AWS_SECRET_ACCESS_KEY=SECRET,
            AWS_SESSION_TOKEN="fixture-session",
            AWS_REGION="us-east-1",
        )
        self.assert_bedrock_signature()

    def assert_bedrock_signature(self) -> None:
        self.finish(self.launch("send"), json.dumps({"selector": "sonnet@aws-bedrock"}))
        path, headers, body = self.model_server.received
        self.assertTrue(path.startswith("/model/") and path.endswith("/invoke-with-response-stream"))
        self.assertFalse(SECRET.encode() in body)
        self.assertTrue(headers.get_all("X-Amz-Security-Token") == ["fixture-session"])
        auth = headers["Authorization"]
        self.assertTrue(auth.startswith("AWS4-HMAC-SHA256 Credential=fixture-access/"))
        self.assertIn("/us-east-1/bedrock/aws4_request", auth)
        signed = auth.split("SignedHeaders=")[1].split(",")[0].split(";")
        self.assertIn("x-amz-security-token", signed)
        try:
            from botocore.auth import SigV4Auth
            from botocore.awsrequest import AWSRequest
            from botocore.credentials import Credentials
        except ImportError:
            self.skipTest("Use the repo's uv environment for independent boto verification")

        class WireSigner(SigV4Auth):
            def headers_to_sign(self, request):
                # Replay libcurl's SignedHeaders. Botocore normally omits User-Agent.
                return request.headers

        verifier = WireSigner(Credentials("fixture-access", SECRET, "fixture-session"), "bedrock", "us-east-1")
        request = AWSRequest(
            method="POST",
            url="http://" + headers["Host"] + path,
            headers={name: headers[name] for name in signed},
            data=body,
        )
        request.context["timestamp"] = headers["X-Amz-Date"]
        text = verifier.string_to_sign(request, verifier.canonical_request(request))
        self.assertTrue(hmac.compare_digest(verifier.signature(text, request), auth.split("Signature=")[1]))

    def aws_profile(self, profile: str = "smoke") -> Path:
        self.path.parent.mkdir(mode=0o700)
        self.path.with_name("klaude-config.yaml").write_text(
            f"provider_list:\n  - provider_name: aws-bedrock\n    aws_region: us-east-1\n    aws_profile: '{profile}'\n"
        )
        config = self.home / "aws.config"
        self.env.update(
            AWS_CONFIG_FILE=str(config),
            AWS_SHARED_CREDENTIALS_FILE=str(self.home / "credentials"),
            PATH=str(self.home),
            OPENAI_API_KEY=SECRET,
            AWS_PROFILE="unrelated",
            AWS_EC2_METADATA_DISABLED="true",
        )
        config.write_text(f"[profile {profile}]\nsso_session = work\n")
        return config

    def fake_aws(self) -> Path:
        aws = self.home / "aws"
        aws.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$@" > "$HOME/invocation"\n'
            'test -z "$OPENAI_API_KEY$AWS_PROFILE$AWS_ACCESS_KEY_ID$AWS_SECRET_ACCESS_KEY$AWS_SESSION_TOKEN" || exit 4\n'
            'test "$AWS_CONFIG_FILE" = "$HOME/aws.config" || exit 5\n'
            'test "$AWS_EC2_METADATA_DISABLED" = true || exit 6\n'
            "if read -r unwanted; then exit 7; fi\n"
            '/bin/cat "$HOME/response" >&2\n'
            '/bin/cat "$HOME/response"\n'
            'test ! -f "$HOME/reject"\n'
        )
        aws.chmod(0o700)
        response = self.home / "response"
        response.write_text(
            json.dumps(
                {
                    "Version": 1,
                    "AccessKeyId": "fixture-access",
                    "SecretAccessKey": SECRET,
                    "SessionToken": "fixture-session",
                    "Expiration": "2100-03-04T12:00:00+00:00",
                }
            )
        )
        return response

    def test_bedrock_dynamic_profiles(self) -> None:
        profile = "smoke;literal"
        config = self.aws_profile(profile)
        self.fake_aws()
        for source in [
            "sso_session = work",
            "sso_start_url = https://invalid",
            "role_arn = fixture",
            "credential_process = /bin/false",
        ]:
            with self.subTest(source=source):
                config.write_text(f"[profile {profile}]\n{source}\n")
                self.assert_bedrock_signature()
                self.assertEqual(
                    (self.home / "invocation").read_text().splitlines(),
                    [
                        "configure",
                        "export-credentials",
                        "--profile",
                        profile,
                        "--format",
                        "process",
                        "--no-cli-pager",
                        "--no-cli-auto-prompt",
                    ],
                )
                self.assertFalse(self.path.exists())

    def test_bedrock_dynamic_rejection_never_uses_alternate_keys(self) -> None:
        self.aws_profile()
        (self.home / "credentials").write_text("[smoke]\naws_access_key_id=wrong\naws_secret_access_key=unrelated\n")
        self.assertIn("AWS CLI v2", self.check("sonnet@aws-bedrock", status=1))
        response = self.fake_aws()
        (self.home / "reject").touch()
        self.assertIn("could not export", self.check("sonnet@aws-bedrock", status=1))
        (self.home / "reject").rename(self.home / "accepted")
        for body in [
            SECRET,
            SECRET * 6000,
            '{"Version":1}',
            '{"Version":1,"AccessKeyId":"fixture","SecretAccessKey":"s","Expiration":"2000-01-01T00:00:00Z"}',
        ]:
            response.write_text(body)
            self.assertIn("AWS CLI", self.check("sonnet@aws-bedrock", status=1))
        self.assertFalse(self.path.exists())

    def test_bedrock_static_and_explicit_keys_skip_the_cli(self) -> None:
        config = self.aws_profile()
        self.fake_aws()
        config.write_text("[profile smoke]\ncredential_process = /bin/false\n")
        (self.home / "credentials").write_text("[smoke]\naws_access_key_id=shared\naws_secret_access_key=static\n")
        self.check("sonnet@aws-bedrock", aws_access_key="shared", aws_secret_key="static")
        config.write_text("[profile smoke]\nrole_arn = fixture\n")
        self.env.update(AWS_ACCESS_KEY_ID="direct", AWS_SECRET_ACCESS_KEY=SECRET)
        self.check("sonnet@aws-bedrock", aws_access_key="direct", aws_secret_key=SECRET)
        self.assertFalse((self.home / "invocation").exists())

    def test_logout_waits_for_inflight_refresh(self) -> None:
        self.expired()
        self.server.release.clear()
        refreshing = self.refreshing()
        try:
            self.assertTrue(self.server.called.wait(8))
            logout = self.launch("logout", "chatgpt")
            assert logout.stdin
            logout.stdin.write(b"y\n")
            logout.stdin.flush()
            time.sleep(0.35)
            self.assertIsNone(logout.poll())
        finally:
            self.server.release.set()
        self.finish(refreshing)
        self.finish(logout)
        self.assertEqual(self.store(), {"unrelated": True})

    def test_refresh_failures_do_not_replay_or_replace_state(self) -> None:
        self.expired()
        original = self.path.read_bytes()
        for status, data in [
            (400, {"error": {"code": "refresh_token_invalidated", "message": SECRET}}),
            (401, {"error": SECRET}),
            (503, SECRET.encode()),
            (0, b""),
            (200, b"invalid json"),
            (200, {"access_token": SECRET, "expires_in": 0}),
            (200, {"access_token": SECRET, "scope": "profile"}),
        ]:
            self.server.reply = (status, data)
            self.server.requests = []
            output = self.check(CHATGPT, status=1)
            self.assertEqual("klaude login chatgpt" in output, status in {400, 401})
            self.assertTrue(self.path.read_bytes() == original)
            self.assertEqual(len(self.server.requests), 1)
        self.env["CURL_CA_BUNDLE"] = str(self.home / "missing-ca")
        self.server.requests = []
        self.check(CHATGPT, status=1)
        self.assertEqual(len(self.server.requests), 0)

    def test_api_keys_environment_precedence_and_bedrock(self) -> None:
        self.finish(self.launch("login", "openai"), SECRET + "\n")
        self.check("astra@openai", api_key=SECRET)
        self.env["OPENAI_API_KEY"] = SECRET + "-environment"
        self.check("astra@openai", api_key=SECRET + "-environment")
        self.finish(self.launch("login", "openai"), "n\n")
        self.assertTrue(self.store()["env"]["OPENAI_API_KEY"] == SECRET)
        self.finish(self.launch("logout", "openai"), "y\n")
        self.assertFalse(self.path.exists())
        self.finish(self.launch("login", "aws_bedrock"), "test-access\n" + SECRET + "\nus-east-1\n")
        self.check("sonnet@aws-bedrock", aws_secret_key=SECRET, aws_access_key="test-access", aws_region="us-east-1")
        self.finish(self.launch("login", "bedrock"), "n\nn\nn\n")
        self.finish(self.launch("logout", "aws-bedrock"), "yes\n")
        self.assertFalse(self.path.exists())
        self.finish(self.launch("login", "bedrock"), "test-access\n\n", status=1)
        self.assertFalse(self.path.exists())
        self.finish(self.launch("login", "bedrock"), "test-access\n" + SECRET + "\ninvalid.example\n", status=1)
        self.assertFalse(self.path.exists())
        config = self.path.with_name("klaude-config.yaml")
        config.write_text(
            "provider_list:\n  - provider_name: aws-bedrock\n    aws_region: us-west-2\n    aws_profile: smoke\n"
        )
        self.check("sonnet@aws-bedrock", status=1)
        credentials = self.home / "credentials"
        credentials.write_text(
            f"[smoke]\naws_access_key_id=test-id\naws_secret_access_key={SECRET}\naws_session_token=session\n"
        )
        credentials.chmod(0o600)
        self.env["AWS_SHARED_CREDENTIALS_FILE"] = str(credentials)
        self.check("sonnet@aws-bedrock", aws_access_key="test-id", aws_secret_key=SECRET, aws_session_token="session")

    def test_atomic_store_and_python_lock(self) -> None:
        names = ["OPENAI", "ANTHROPIC", "GEMINI", "OPENROUTER", "BRAVE", "DEEPSEEK", "MOONSHOT", "YOUTU"]
        self.path.parent.mkdir(mode=0o700)
        with self.path.with_suffix(".lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            children = [self.launch("login", name + "_API_KEY") for name in names]
            for child in children:
                assert child.stdin
                child.stdin.write((SECRET + "\n").encode())
                child.stdin.flush()
            time.sleep(0.4)
            self.assertTrue(all(child.poll() is None for child in children))
            self.assertFalse(self.path.exists())
            self.path.write_text('{"unrelated":true}')
            self.path.chmod(0o644)
        for child in children:
            self.finish(child)
        saved = self.store()
        self.assertTrue(saved["unrelated"])
        self.assertEqual(set(saved["env"]), {name + "_API_KEY" for name in names})
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual({p.name for p in self.path.parent.iterdir()}, {"klaude-auth.json", "klaude-auth.lock"})

    def test_reject_corrupt_or_symlinked_store_and_unwritable_lock(self) -> None:
        self.path.parent.mkdir(mode=0o700)
        self.path.write_text("{")
        self.finish(self.launch("login", "openai"), SECRET + "\n", status=1)
        self.assertEqual(self.path.read_text(), "{")
        original = self.path.with_name("original")
        self.path.rename(original)
        original.write_text("{}")
        self.path.symlink_to(original)
        self.finish(self.launch("login", "openai"), SECRET + "\n", status=1)
        self.assertTrue(self.path.is_symlink())
        self.assertEqual(original.read_text(), "{}")
        self.path.rename(self.path.with_name("link"))
        self.path.with_suffix(".lock").mkdir(exist_ok=True)
        self.finish(self.launch("login", "openai"), SECRET + "\n", status=1)
        self.assertFalse(self.path.exists())

    def test_tty_picker_and_hidden_key_restore_terminal(self) -> None:
        master, slave = pty.openpty()
        self.addCleanup(os.close, slave)
        self.addCleanup(os.close, master)
        termios.tcsetwinsize(slave, (8, 32))
        before = termios.tcgetattr(slave)
        output = bytearray()

        def expect(marker: bytes) -> None:
            start = len(output)
            while marker not in output[start:]:
                self.assertTrue(select.select([master], [], [], 5)[0], "Missing terminal prompt")
                output.extend(os.read(master, 65536))

        child = self.launch("login", tty=slave)
        expect(b"Select provider to login")
        for name in (b"AWS Bedrock", b"Anthropic", b"OpenAI"):
            os.write(master, b"\x1b[B")
            expect(b"\xe2\x86\x92 " + name)
        os.write(master, b"\r")
        expect(b"Enter OPENAI_API_KEY")
        self.assertFalse(termios.tcgetattr(slave)[3] & termios.ECHO)
        os.write(master, (SECRET + "\r").encode())
        expect(b"saved successfully")
        self.assertEqual(child.wait(timeout=5), 0)
        self.assertFalse(SECRET.encode() in output)
        self.assertEqual(termios.tcgetattr(slave), before)
        self.check("astra@openai", api_key=SECRET)
        child = self.launch("login", tty=slave)
        expect(b"Select provider to login")
        os.write(master, b"\x1b[B\x1b[B\t")
        expect(b"Enter ANTHROPIC_API_KEY")
        os.write(master, SECRET.encode() + b"\x03")
        self.assertEqual(child.wait(timeout=5), 1)
        self.assertEqual(termios.tcgetattr(slave), before)
        self.assertNotIn("ANTHROPIC_API_KEY", self.store()["env"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
