"""Run with uv run --offline --no-sync tests/blood/background/compare.py."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import math
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from filelock import FileLock

from klaude_code.agent import cache_warmer as warmer
from klaude_code.agent import memory_consolidation as memory
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.models import Usage
from klaude_code.session.codec import encode_jsonl_line

type Row = dict[str, Any]
ROOT = Path(__file__).resolve().parents[3]
FAKE = "only-local-test"
TOKEN = "sk-proj-notarealkey1234567890123456"
HIT = {"input_tokens": 120_000, "cached_tokens": 60_000, "provider": "fixture", "model_name": "gpt-4o"}
CITE = "<oai-mem-citation><rollout_ids>sess_old sess_old</rollout_ids></oai-mem-citation>"


def build(stage: Path) -> Path:
    binary = stage / "background"
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", Path(__file__).with_name("driver.blood"), binary],
        check=True,
        timeout=180,
    )
    return binary


def command(binary: Path, port: int) -> list[str]:
    args = [str(binary.resolve())]
    if port and sys.platform == "darwin":
        policy = '(version 1)(allow default)(deny network-outbound (remote ip "*:*"))'
        policy += f'(allow network-outbound (remote tcp "localhost:{port}"))'
        args[:0] = ["/usr/bin/sandbox-exec", "-p", policy]
    return args


def runtime_env(home: Path, port: int, disabled: bool = False) -> dict[str, str]:
    env = {
        "HOME": str(home),
        "TMPDIR": str(home),
        "PATH": "/usr/bin:/bin",
        "KLAUDE_BACKGROUND_MEMORY": "0" if disabled else "1",
    }
    if port:
        env["OPENAI_BASE_URL"] = f"http://127.0.0.1:{port}/v1"
        env["ANTHROPIC_BEDROCK_BASE_URL"] = f"http://127.0.0.1:{port}"
    return env


def execute(driver: Path, home: Path, rows: list[Row], port: int = 0, *, disabled: bool = False) -> list[Row]:
    work = home / "work"
    work.mkdir(exist_ok=True)
    env = runtime_env(home, port, disabled)
    cmd = command(driver, port)
    result = subprocess.run(cmd, env=env, cwd=work, input=json.dumps(rows), text=True, capture_output=True, timeout=14)
    assert result.returncode == 0, (result.stderr, rows[:1])
    assert FAKE not in result.stdout + result.stderr
    output = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(output) == len(rows)
    return output


def compare_decisions(driver: Path, home: Path) -> None:
    data: list[Row] = []
    expected: list[Row] = []
    param = llm_param.LLMCallParameter(input=[])
    usage = Usage(input_tokens=6000, cached_tokens=19000, cache_write_tokens=1000)
    for protocol in ("anthropic", "bedrock", "responses", "chatgpt_oauth", "openai", "openrouter", "google"):
        for name in (
            "gpt-4o",
            "gpt-5",
            "gpt-5.5",
            "openai/gpt-5.5-pro:xhigh",
            "gpt-5.6-sol",
            "gpt-6.3-astra",
            "unknown",
        ):
            for retention in (None, "short", "long", "none"):
                model = llm_param.LLMConfigParameter.model_validate(
                    {
                        "model_id": name,
                        "protocol": protocol,
                        "cache_retention": retention,
                        "cost": {"input": 5, "output": 25, "cache_read": 0.5, "cache_write": 6.25},
                    }
                )
                for idle in (True, False):
                    decision = warmer.evaluate(
                        model, param, usage, phase="idle" if idle else "streaming", at=datetime.fromtimestamp(0, UTC)
                    )
                    data.append(
                        {
                            "kind": "compare",
                            "model": model.model_dump(mode="json"),
                            "usage": usage.model_dump(mode="json"),
                            "idle": idle,
                        }
                    )
                    expected.append(
                        {
                            "ttl": warmer.get_prompt_cache_ttl_s(model, param) or 0,
                            "replayable": warmer.is_replayable(model, param),
                            "savings": decision.expected_savings,
                            "warm": decision.action == "warm",
                        }
                    )
    for row, actual, wanted in zip(data, execute(driver, home, data), expected, strict=True):
        assert math.isclose(actual.pop("savings"), wanted.pop("savings"), abs_tol=1e-12) and actual == wanted, (
            row,
            actual,
            wanted,
        )
    print(f"{len(data)} TTL, replay and cost decisions matched Python")


class Endpoint(ThreadingHTTPServer):
    def __init__(self, home: Path) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.home = home
        self.mode = ""
        self.calls: list[Row] = []
        self.errors: list[str] = []
        self.work = (home / "work").resolve()
        self.work.mkdir()
        self.project = home / ".klaude/projects" / str(self.work).strip("/").replace("/", "-")
        self.store = self.project / "memory"
        self.state = self.store / "consolidation_state.json"

    def seed(self, sid: str, text: str = "", **meta: object) -> Path:
        directory = self.project / "sessions" / sid
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "meta.json").write_text(
            json.dumps({"id": sid, "work_dir": str(self.work), "updated_at": 10, **meta})
        )
        row = message.UserMessage(parts=[message.TextPart(text=text or f"Use uv. Token {TOKEN}. " + "detail " * 36)])
        (directory / "events.jsonl").write_text(encode_jsonl_line(row) + "\n")
        return directory

    def run(self, driver: Path, **case: object) -> Row:
        disabled = case.pop("disabled", False) is True
        self.calls.clear()
        self.errors.clear()
        row = {"port": self.server_port, "kind": "memory", **case}
        [result] = execute(driver, self.home, [row], self.server_port, disabled=disabled)
        assert not self.errors and not result.get("fault"), (row, self.errors, result)
        if row["kind"] == "memory":
            assert result == {"idle": True, "history": []}
        else:
            assert not result["active"] and not result["projected"]
        return result

    def reply(self, session: str) -> str:
        if session.startswith("memory-p1-"):
            if self.mode == "changed":
                self.seed("sess_old", updated_at=11)
            if self.mode == "invalid":
                return "not JSON"
            if self.mode == "empty":
                return "{}"
            row = {
                "raw_memory": "Use uv " + TOKEN,
                "rollout_summary": "Summary " + TOKEN,
                "rollout_slug": " utf8 标题 /slug ",
            }
            return "```json\n" + json.dumps(row) + "\n```"
        if self.mode == "edit":
            (self.store / "MEMORY.md").write_text("manual edit")
        if self.mode == "stale":
            state = json.loads(self.state.read_text())
            state["sessions"]["sess_old"]["raw_memory"] = "newer fact"
            self.state.write_text(json.dumps(state))
        return json.dumps({"memory_summary": "Use uv " + TOKEN, "memory_index": "# Rules " + TOKEN})


class Handler(BaseHTTPRequestHandler):
    server: Endpoint

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        model = self.server
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        session = self.headers.get("x-session-id", "")
        model.calls.append({"session": session, "body": req})
        if self.path == "/model/claude-sonnet-5-5/invoke-with-response-stream":
            if not self.headers.get("Authorization", "").startswith("AWS4-HMAC-SHA256 Credential=local-access/"):
                model.errors.append("unexpected Bedrock signature")
        elif self.headers.get("x-api-key") != FAKE and self.headers.get("Authorization") != "Bearer " + FAKE:
            model.errors.append("unexpected credentials")
        if model.mode == "fail" or (model.mode == "retry" and len(model.calls) == 1):
            self.send_error(503)
            return
        if model.mode == "hold":
            time.sleep(0.25)
        frames: list[Row]
        if self.path == "/v1/chat/completions":
            if session.startswith(("memory-p1-", "memory-p2-")):
                if TOKEN in str(req):
                    model.errors.append("unsafe memory request")
                text = model.reply(session)
            elif model.mode == "cli":
                text = "Local title"
                if req.get("tools") and "[SUGGESTION MODE:" not in str(req["messages"][-1]):
                    deadline = time.monotonic() + 4
                    while not (model.store / "memory_summary.md").is_file() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    text = "Done " + CITE
            else:
                model.errors.append("unexpected non-memory request")
                self.send_error(400)
                return
            frames = [
                {"choices": [{"delta": {"content": text}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
        elif self.path == "/v1/responses":
            usage = {"input_tokens": 120000, "input_tokens_details": {"cached_tokens": 120000}, "output_tokens": 16}
            frames = [{"type": "response.completed", "response": {"id": "r", "status": "completed", "usage": usage}}]
        elif self.path.startswith("/v1/messages"):
            read = 0 if model.mode == "miss" else 120000
            frames = [
                {
                    "type": "message",
                    "id": "warm",
                    "stop_reason": "error" if model.mode == "terminal" else "max_tokens",
                    "content": [{"type": "text", "text": "discard"}],
                    "usage": {"cache_read_input_tokens": read, "output_tokens": 1},
                }
            ]
        else:
            model.errors.append(f"invalid endpoint {self.path}")
            self.send_error(404)
            return
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for frame in frames:
                self.wfile.write(f"data: {json.dumps(frame)}\n\n".encode())


@contextlib.contextmanager
def isolated() -> Iterator[Endpoint]:
    with tempfile.TemporaryDirectory(prefix="klaude-background-") as tmp, Endpoint(Path(tmp).resolve()) as model:
        thread = threading.Thread(target=model.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield model
        finally:
            model.shutdown()
            thread.join()


def check_memory(driver: Path) -> None:
    with isolated() as m:
        old = m.seed("sess_old")
        m.seed("root_now")
        m.seed("tiny", "hello")
        for key, value in [
            ("parent_session_id", "other"),
            ("sub_agent_state", {"agent": "child"}),
            ("work_dir", str(m.home)),
            ("runtime", {"active_turn": {"id": 1}}),
            ("follow_up_queue", [{}]),
            ("pending_follow_ups", [{}]),
            ("headless_queued_turn", {"id": 1}),
            ("headless_queued_prompt", "queued"),
        ]:
            extra: Row = {key: value}
            m.seed("skip_" + key, **extra)
        for case in ({"child": True}, {"vanilla": True}, {"disabled": True}):
            m.run(driver, **case)
            assert not m.calls and not m.state.exists()

        m.run(driver)
        first, second = m.calls
        assert first["session"] == "memory-p1-sess_old"
        assert second["session"] == f"memory-p2-{m.project.name[:24]}"
        for call, limit, prompt in [
            (first, 1500, memory.PHASE1_EXTRACTION_SYSTEM_PROMPT),
            (second, 3500, memory.PHASE2_CONSOLIDATION_SYSTEM_PROMPT),
        ]:
            body = call["body"]
            assert body["model"] == "small" and body["max_tokens"] == limit and not body.get("tools")
            assert body["messages"][0] == {"role": "system", "content": prompt}
        transcript = memory._serialize_session_events_for_phase1(old / "events.jsonl")
        assert (
            first["body"]["messages"][1]["content"][0]["text"] == f'<session id="sess_old">\n{transcript}\n</session>'
        )
        state = memory.MemoryConsolidationState.model_validate_json(m.state.read_text())
        assert state.work_dir == str(m.work) and set(state.sessions) == {"sess_old", "tiny"}
        assert state.sessions["tiny"].raw_memory == "" and state.sessions["tiny"].schema_version == 2
        entry = state.sessions["sess_old"]
        assert entry.rollout_slug == "utf8-slug" and entry.raw_memory == "Use uv [REDACTED_API_KEY]"
        assert (m.store / "rollout_summaries/sess_old.md").read_text() == "Summary [REDACTED_API_KEY]\n"
        summary, index = m.store / "memory_summary.md", m.store / "MEMORY.md"
        assert summary.read_text() == "v1\n\nUse uv [REDACTED_API_KEY]\n"
        assert index.read_text() == "# Rules [REDACTED_API_KEY]\n"
        assert state.last_phase2_fingerprint == memory._phase2_fingerprint([entry])
        assert state.last_phase2_index_sha == hashlib.sha256(index.read_bytes()).hexdigest()
        assert TOKEN not in m.state.read_text()
        m.run(driver)
        assert not m.calls
        m.run(driver, disabled=True, citation=CITE)
        current = json.loads(m.state.read_text())
        rec = current["sessions"]["sess_old"]
        assert rec["usage_count"] == 1 and rec["last_usage"] > 0 and not m.calls
        m.run(driver)
        assert not m.calls
        index.write_text("Edited " + TOKEN)
        summary.write_text("v1\n\nExisting " + TOKEN)
        m.run(driver)
        [call] = m.calls
        assert call["session"] == second["session"]
        assert "Edited [REDACTED_API_KEY]" in str(call) and "Existing [REDACTED_API_KEY]" in str(call)
        rec["last_usage"] = rec["generated_at"] = 1
        m.state.write_text(json.dumps(current))
        m.run(driver)
        assert not m.calls and not summary.exists() and index.is_file()
        assert json.loads(m.state.read_text())["last_phase2_fingerprint"] == ""

    with isolated() as m:
        m.seed("sess_old")
        m.store.mkdir()
        for broken in ("{", '{"sessions": []}', '{"sessions":{"sess_old":{"session_id": "sess_old"}}}'):
            m.state.write_text(broken)
            m.run(driver, citation=CITE)
            assert not m.calls and m.state.read_text() == broken
        legacy = {"session_id": "sess_old", "generated_at": 1, "source_updated_at": 10, "usage_count": 3}
        m.state.write_text(json.dumps({"sessions": {"sess_old": legacy}}))
        m.run(driver, no_fast=True)
        assert len(m.calls) == 2 and all(call["body"]["model"] == "claude-sonnet-5-5" for call in m.calls)
        assert json.loads(m.state.read_text())["sessions"]["sess_old"]["usage_count"] == 3
        owner = json.dumps({"work_dir": str(m.home)})
        m.state.write_text(owner)
        m.run(driver)
        key = hashlib.sha256(str(m.work).encode()).hexdigest()[:12]
        assert len(m.calls) == 2 and (m.store / f"ws_{key}/MEMORY.md").is_file() and m.state.read_text() == owner
    with isolated() as m, ThreadPoolExecutor(max_workers=1) as pool:
        m.seed("sess_old")
        m.store.mkdir()
        lock = FileLock(str(m.store / ".consolidation.lock"), timeout=3)
        with lock:
            pending = pool.submit(m.run, driver)
            time.sleep(0.25)
            assert not pending.done() and not m.calls
            m.seed("sess_old", updated_at=11)
        pending.result(timeout=4)
        assert json.loads(m.state.read_text())["sessions"]["sess_old"]["source_updated_at"] == 11
        with lock:
            steady = pool.submit(m.run, driver)
            steady.result(timeout=3)
            assert not m.calls

    with isolated() as m:
        for i in range(10):
            m.seed(f"session_{i}", updated_at=i)
        m.run(driver)
        assert [call["session"] for call in m.calls[:-1]] == [f"memory-p1-session_{i}" for i in range(9, 1, -1)]
        assert m.calls[-1]["session"].startswith("memory-p2-")

    for mode, count in [
        ("invalid", 1),
        ("changed", 1),
        ("empty", 1),
        ("stale", 2),
        ("edit", 2),
        ("fail", 2),
        ("retry", 3),
    ]:
        with isolated() as m:
            m.seed("sess_old")
            m.mode = mode
            m.run(driver)
            assert len(m.calls) == count, mode
            assert (m.store / "memory_summary.md").exists() == (mode == "retry"), mode
            assert m.state.exists() == (mode in {"empty", "stale", "edit", "retry"}), mode
            if mode == "edit":
                assert (m.store / "MEMORY.md").read_text() == "manual edit"
            if mode == "stale":
                assert json.loads(m.state.read_text())["sessions"]["sess_old"]["raw_memory"] == "newer fact"
    print("Memory prompts, filtering, redaction, state, citations, expiry, isolation, retries and stale writes passed")


def check_warm(driver: Path) -> None:
    silent = {**HIT, "cached_tokens": 0}
    skipped: list[Row] = [
        {"child": True},
        {"mode": "off"},
        {"action": "disable"},
        {"action": "disable_provider"},
        {"action": "invalid_config"},
        {"action": "model"},
        {"action": "compact"},
        {"settle": True},
        {"cache_retention": "none"},
        {"mode": "always", "settle": True, "cache_retention": "long"},
        {"elapsed": 269},
        {"elapsed": 286},
        {"thinking": {"type": "enabled", "budget_tokens": 2048}},
        {"usage": None, "previous": HIT},
        {"usage": {"output_tokens": 3}},
        {"usage": silent},
        {"kind": "responses", "usage": silent, "previous": HIT},
        {"cost": None},
        {"cost": {"input": 5, "cache_read": 0.5, "output": 25, "currency": "CNY"}},
        {"usage": {"input_tokens": 300, "cached_tokens": 300}},
    ]
    for case in skipped:
        with isolated() as m:
            result = m.run(driver, **{"kind": "warm", "usage": HIT, **case})
            assert not m.calls and not result["history"], case

    for case, count, reason in [
        ({"cycles": 15}, 13, "one-hour safety limit reached"),
        ({"cycles": 8, "settle": True, "mode": "always"}, 6, "30-minute idle safety limit reached"),
        ({"kind": "responses", "usage": silent}, 1, None),
        ({"kind": "responses", "usage": silent, "previous": HIT, "action": "reset"}, 1, None),
        ({"usage": {**silent, "cache_write_tokens": 8000}}, 1, None),
    ]:
        with isolated() as m:
            result = m.run(driver, **{"kind": "warm", "usage": HIT, **case})
            assert result["status"]["reason"] == reason, result["status"]
            assert len(m.calls) == result["warm"] == len(result["history"]) == count
            cap, field = (16, "max_output_tokens") if "kind" in case else (1, "max_tokens")
            wire = {**result["request"], field: cap}
            for call, row in zip(m.calls, result["history"], strict=True):
                assert call == {"session": "root_now", "body": wire}
                entry = message.LLMRequestEntry.model_validate(row["data"])
                assert entry.kind == "cache_warm" and entry.status == "completed" and entry.label is None
                assert entry.options and entry.options["max_tokens"] == cap and "real request" not in str(row)
                assert entry.usage and entry.usage.cached_tokens == 120000 and entry.usage.output_tokens == cap
                assert entry.completed_at and entry.started_at <= entry.completed_at
                if cap == 1:
                    assert entry.first_token_at is not None

    for action in ("cancel_model", "cancel_replace", "cancel_settle", "cancel_close"):
        with isolated() as m:
            m.mode = "hold"
            result = m.run(driver, kind="warm", usage=HIT, action=action)
            assert len(m.calls) == 1 and not result["history"], action
    for mode in ("miss", "terminal", "fail"):
        with isolated() as m:
            m.mode = mode
            result = m.run(driver, kind="warm", usage=HIT, cycles=2)
            assert len(m.calls) == 1 and result["status"]["state"] == "inactive", mode
            assert result["warm"] == (0 if mode == "fail" else 1)
            if mode == "terminal":
                assert result["history"][0]["data"]["status"] == "error"
    with isolated() as m:
        m.mode = "fail"
        result = m.run(driver, kind="bedrock", usage=HIT, cycles=2)
        assert len(m.calls) == 1 and result["status"]["state"] == "inactive" and not result["history"]
    print(
        f"{len(skipped)} no-send cases, exact replay, safety windows, cancellation, terminal usage and ledger isolation passed"
    )


def check_cli(binary: Path) -> None:
    with isolated() as m:
        m.mode = "cli"
        m.seed("sess_old")
        (m.home / ".klaude/klaude-config.yaml").write_text(f"""main_model: local
fast_model: local
provider_list:
  - provider_name: fixture
    protocol: openai
    api_key: {FAKE}
    base_url: http://127.0.0.1:{m.server_port}/v1
    model_list:
      - model_name: local
        model_id: local
        context_limit: 64000
        max_tokens: 4096
""")
        env = runtime_env(m.home, m.server_port)
        env.update(
            SHELL="/bin/bash",
            KLAUDE_ASSETS=str(ROOT / "src/klaude_code"),
            _KLAUDE_STARTUP_UPGRADED="1",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_ALLOW_PROTOCOL="file",
        )
        cmd = [*command(binary, m.server_port), "run", "test local memory", "--wait", "--timeout", "10", "--json"]
        proc = subprocess.run(cmd, cwd=m.work, env=env, input="", text=True, capture_output=True, timeout=20)
        assert proc.returncode == 0 and not m.errors, (proc.stderr, m.errors)
        assert json.loads(proc.stdout)["state"] == "idle"
        sessions = [r["session"] for r in m.calls if r["session"].startswith("memory-p")]
        assert sessions == ["memory-p1-sess_old", f"memory-p2-{m.project.name[:24]}"]
        deadline = time.monotonic() + 2
        while True:
            state = memory.MemoryConsolidationState.model_validate_json(m.state.read_text())
            if state.sessions["sess_old"].usage_count:
                break
            assert time.monotonic() < deadline, "citation feedback missing"
            time.sleep(0.01)
        assert state.last_phase2_fingerprint and state.sessions["sess_old"].usage_count == 1
        print("Native CLI ran both memory phases alongside the main reply and recorded one citation")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, help="Reuse a previously built background test driver")
    parser.add_argument("--cli", type=Path, help="Also verify a complete headless run with this native binary")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="klaude-background-build-") as tmp:
        stage = Path(tmp).resolve()
        driver = args.driver or build(stage)
        compare_decisions(driver, stage)
        check_memory(driver)
        check_warm(driver)
        if args.cli:
            check_cli(args.cli)


if __name__ == "__main__":
    main()
