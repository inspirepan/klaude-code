"""Compare the Python hint helpers and exercise native asynchronous calls on loopback."""

from __future__ import annotations

import argparse
import contextlib
import json
import subprocess
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from klaude_code.agent.prompt_suggestion.prompt_suggestion import _finalize_result, should_suggest
from klaude_code.agent.session_title import _build_session_title_input, _normalize_session_title
from klaude_code.prompts.prompt_suggestion import PROMPT_SUGGESTION_PROMPT
from klaude_code.prompts.session_title import SESSION_TITLE_SYSTEM_PROMPT
from klaude_code.protocol import message
from klaude_code.protocol.models import Usage
from klaude_code.session.session import Session

ROOT = Path(__file__).resolve().parents[3]
SECRET = "only-local-test"
type Row = dict[str, Any]


def build(stage: Path) -> Path:
    binary = stage / "hints"
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", Path(__file__).with_name("driver.blood"), binary],
        check=True,
        timeout=180,
    )
    return binary


def run(driver: Path, cases: list[Row]) -> list[Row]:
    with tempfile.TemporaryDirectory(prefix="hints-home-") as home:
        (Path(home) / "session").mkdir()
        result = subprocess.run(
            [driver],
            env={"HOME": home, "PATH": "/usr/bin:/bin"},
            cwd=home,
            input=json.dumps(cases),
            text=True,
            capture_output=True,
            check=True,
            timeout=15,
        )
        assert SECRET not in result.stdout + result.stderr
        answers = [json.loads(line) for line in result.stdout.splitlines()]
        assert len(answers) == len(cases)
        path = Path(home) / "session/events.jsonl"
        if path.exists():
            stored = path.read_text()
            assert SECRET not in stored and "PromptSuggestionEntry" in stored
        return answers


def compare_helpers(driver: Path) -> None:
    cases: list[Row] = []
    expected: list[Row] = []

    def add(
        raw: str = "",
        users: tuple[str, ...] = (),
        previous: str = "",
        assistants: int = 0,
        stop: message.StopReason = "stop",
        usage: Usage | None = None,
    ) -> None:
        history = [message.AssistantMessage(parts=[], stop_reason=stop, usage=usage) for _ in range(assistants)]
        rows = [
            {"type": "AssistantMessage", "data": item.model_dump(mode="json", exclude_none=True)} for item in history
        ]
        session = cast(Session, SimpleNamespace(conversation_history=history))
        request = None
        if users:
            prior = previous if len(users) > 1 else None
            content = _build_session_title_input(list(users), previous_title=prior)[0]
            request = {
                "system": SESSION_TITLE_SYSTEM_PROMPT,
                "messages": [
                    {"role": "user", "parts": [{"type": "text", "text": message.join_text_parts(content.parts)}]}
                ],
                "max_tokens": 4096,
                "tools": [],
            }
        cases.append({"raw": raw, "users": users, "previous": previous, "history": rows})
        expected.append(
            {
                "title": _normalize_session_title(raw) or "",
                "suggestion": _finalize_result(raw).suggestion or "",
                "request": request,
                "allowed": should_suggest(session) is None,
            }
        )

    for raw in [
        "",
        "\n",
        "‘’",
        "  引用  | \n多行 | 第二段 ",
        "中文📁" * 100,
        '"quoted"',
        "“commit this”",
        "  [ DONE ] ",
        "[Done]",
        " [dOnE] ",
        "[Done] next",
        "[done ] please",
        "hello\nworld",
        "**bold**",
        "run the tests",
        "next 年",
        "多谢",
        "this is ready",
        "greatly improve",
        "今天先别提交，先跑一下单测。",
        "excellent中文",
        "中文thanks",
        "中文\u3000空白",
        "|",
        "one |two| three",
        "abc\tdef",
        "error *value*",
    ]:
        add(raw)
    for prefix in (
        "thanks",
        "nice",
        "great",
        "that's",
        "I can",
        "I'm",
        "I'll",
        "Here is",
        "Here are",
        "I think",
        "I've",
        "sure,",
        "certainly",
        "of course",
        "you should",
        "let me",
        "looks good",
        "perfect",
        "that worked",
    ):
        for raw in (prefix, prefix.upper() + " run the tests", "tell me if " + prefix + " is appropriate"):
            add(raw)
    for users in [
        ("first",),
        (" first ", "next"),
        ("", "   "),
        ("标题", "", " 我想换个主题\n你好 "),
        ("{previous_title_block}", "{user_messages}"),
    ]:
        add(users=users, previous="  上一个 {user_messages}  ")
    for count in (0, 1, 2, 3):
        for stop in ("stop", "length", "aborted", "error"):
            add(assistants=count, stop=stop)
    for total, cached, written, output in [
        (51000, 50500, 0, 2500),
        (30000, 0, 0, 2500),
        (500, 50500, 0, 2500),
        (10000, 0, 0, 0),
        (10000, 0, 0, 1),
        (40, 200, 9000, 1000),
        (40, 200, 9000, 1001),
    ]:
        add(
            assistants=2,
            usage=Usage(input_tokens=total, cached_tokens=cached, cache_write_tokens=written, output_tokens=output),
        )
    answers = run(driver, cases)
    for case, got, wanted in zip(cases, answers, expected, strict=True):
        assert got == wanted, (case, got, wanted)
    print(f"{len(cases)} native title, suppression and suggestion cases match Python")


class Endpoint(ThreadingHTTPServer):
    def __init__(self, mode: str) -> None:
        super().__init__(("127.0.0.1", 0), Handler)
        self.mode = mode
        self.calls: list[Row] = []
        self.errors: list[str] = []


class Handler(BaseHTTPRequestHandler):
    server: Endpoint

    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_POST(self) -> None:
        if self.path != "/v1/chat/completions" or self.headers.get("Authorization") != f"Bearer {SECRET}":
            self.server.errors.append("invalid model request")
            self.send_error(400)
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        mode = self.server.mode
        body["session"] = self.headers.get("x-session-id")
        self.server.calls.append(body)
        title = not body.get("tools") and not mode.startswith("aux_")
        if mode == "aux_retry" and len(self.server.calls) == 1:
            self.send_error(503)
            return
        if title and mode == "fallback" and body["model"] == "primary":
            self.send_response(429)
            self.end_headers()
            self.wfile.write(b'{"error":{"code":"insufficient_quota","message":"busy"}}')
            return
        text = "“ title | module ”" if title else "run the tests"
        if mode == "empty" and title:
            text = ""
        if mode == "filtered" and not title:
            text = "[DONE]"
        chunk = {"choices": [{"delta": {"content": text}}]}
        payload = json.dumps(chunk, ensure_ascii=False)
        wire = f"data: {payload}\r\n\r\n"
        if mode == "cr":
            before, after = payload.split(":", 1)
            wire = f"\ufeffdata: {before}:\r: ping\rx-fixture: ok\rdata: {after}\r\r"
        if mode != "aux_partial":
            wire += 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\r\n\r\ndata: [DONE]\r\n\r\n'
        with contextlib.suppress(BrokenPipeError, ConnectionResetError):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(wire.encode())


def network(driver: Path, mode: str) -> None:
    with Endpoint(mode) as endpoint:
        thread = threading.Thread(target=endpoint.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            [result] = run(driver, [{"port": endpoint.server_port, "mode": mode}])
        finally:
            endpoint.shutdown()
            thread.join()
        assert not endpoint.errors and not result["active"], (mode, result, endpoint.errors)
        requests = endpoint.calls
        if mode.startswith("aux_"):
            assert result["again"] is None
            if mode == "aux_retry":
                assert len(requests) == 2 and result["text"] == "run the tests"
            elif mode == "aux_partial":
                assert len(requests) == 1 and result["reply"]["error_kind"] == "premature_eof"
            else:
                assert not requests and not result["reply"]
            return
        assert not result["fault"]
        titles = [r for r in requests if not r.get("tools")]
        suggestions = [r for r in requests if r.get("tools")]
        if mode in {"child", "acp"}:
            assert not requests and not result["early"] and not result["suggestion_started"]
            return
        if mode == "cancel":
            assert result["title"] == "Before" and len(result["history"]) == len(result["projected"])
            return
        assert result["early"] == (mode not in {"deferred", "wake"}), mode
        models = {"wake": [], "deferred": ["main"], "fallback": ["primary", "backup"], "empty": ["primary"] * 3}
        assert [r["model"] for r in titles] == models.get(mode, ["primary"]), (mode, [r["model"] for r in titles])
        assert result["title"] == {"wake": "Before", "empty": "Before", "stale": "Before", "manual": "Renamed"}.get(
            mode, "title — module"
        )
        for req in titles:
            assert req["max_tokens"] == 4096 and req["session"] is None
            assert "[2] (latest) next" in str(req["messages"]) and "same system" not in str(req["messages"])
        expected = mode not in {"early", "cold", "failed", "follow"}
        assert len(suggestions) == int(expected) and result["suggestion_started"] == expected, mode
        stored = [r for r in result["history"] if r["type"] == "PromptSuggestionEntry"]
        assert len(stored) == int(expected and mode != "filtered"), mode
        assert all("run the tests" not in str(row) for row in result["projected"])
        if stored:
            assert stored[0]["data"]["text"] == "run the tests"
            assert any(e["type"] == "suggestion" and e["data"]["text"] == "run the tests" for e in result["visible"])
        for req in suggestions:
            assert req["model"] == "main" and req["session"] == "session" and req["max_tokens"] == 4096
            assert req["tools"][0]["function"]["name"] == "Read"
            assert req["messages"][0]["content"] == "same system"
            assert req["messages"][-1]["content"][0]["text"] == PROMPT_SUGGESTION_PROMPT


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path)
    with tempfile.TemporaryDirectory(prefix="hint-tests-") as tmp:
        driver = parser.parse_args().driver or build(Path(tmp))
        compare_helpers(driver)
        modes = (
            "normal",
            "cr",
            "wake",
            "deferred",
            "fallback",
            "empty",
            "stale",
            "manual",
            "cancel",
            "early",
            "cold",
            "failed",
            "follow",
            "filtered",
            "acp",
            "child",
            "aux_retry",
            "aux_partial",
            "aux_cancel",
        )
        for mode in modes:
            network(driver, mode)
        print(f"{len(modes)} isolated async hint and auxiliary HTTP cases passed")
