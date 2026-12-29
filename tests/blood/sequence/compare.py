"""Run real tool sequences against the Python and Blood CLIs with local-only model calls."""

from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shutil
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from tests.blood.process.fixture import ROOT, Cli, Handler, Step, add_shell, isolated

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAAbitOmMAAAAASUVORK5CYII=")
type Call = tuple[str, dict[str, Any]]
type Result = tuple[str, str, str]


def sequence(cli: Cli, prefix: str, calls: list[Call], *, hold: bool = False, child: bool = False) -> Step:
    step = cli.model.add("", hold=hold, child=child)
    step.delta = {
        "tool_calls": [
            {
                "index": i,
                "id": f"{prefix}-{i}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
            }
            for i, (name, args) in enumerate(calls)
        ]
    }
    return step


def persisted(cli: Cli, sid: str) -> list[Result]:
    [events] = (cli.data / "projects").glob(f"*/sessions/{sid}/events.jsonl")
    rows = [json.loads(line) for line in events.read_text().splitlines()]
    return [
        (data["call_id"], data["status"], data["output_text"].replace(str(cli.work), "WORK"))
        for row in rows
        if row["type"] == "ToolResultMessage"
        for data in [row["data"]]
    ]


class VisionGate:
    """Hold a slow answer until the test can inspect independent calls and publication order."""

    def __init__(self, cli: Cli) -> None:
        self.calls: list[str] = []
        self.slow = threading.Event()
        self.fast = threading.Event()
        self.search_slow = threading.Event()
        self.search_fast = threading.Event()
        self.release = threading.Event()
        self.errors: list[str] = []
        path = cli.data / "klaude-config.yaml"
        path.write_text(
            path.read_text()
            .replace("finder: child", "finder: child\n  general-purpose: child")
            .replace("model_id: local", "model_id: local\n        supports_vision: false")
            .replace("fast_model: local", "fast_model: child")
            .replace("model_id: child", "model_id: child\n        supports_vision: true")
            + f"""
web_search:
  providers:
    - provider: openai
      api_key: only-local-search
      base_url: http://127.0.0.1:{cli.model.server_port}/v1
      model: search
"""
        )
        (cli.work / "target.txt").write_text("line one\nline two\nline three\n")
        (cli.work / "picture.png").write_bytes(PNG)
        gate = self

        class Fixture(Handler):
            def search(self, body: dict[str, Any]) -> None:
                query = body["input"].split(": ")[-1]
                gate.calls.append(query)
                if self.headers.get("Authorization") != "Bearer only-local-search" or body["model"] != "search":
                    gate.errors.append("invalid search request")
                if query == "slow-search":
                    gate.search_slow.set()
                    if not gate.release.wait(30):
                        gate.errors.append("search timed out")
                        return
                source = {"type": "url_citation", "url": "https://source.test/", "title": query}
                part = {"type": "output_text", "text": f"answer {query}", "annotations": [source]}
                response = {"output": [{"type": "message", "content": [part]}]}
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(response).encode())
                if query == "fast-search":
                    gate.search_fast.set()

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                body = json.loads(raw)
                if self.path == "/v1/responses":
                    self.search(body)
                    return
                parts = body["messages"][-1]["content"]
                vision = isinstance(parts, list) and any(p["type"] == "image_url" for p in parts)
                if body["model"] != "child" or body.get("tools") or not vision:
                    previous = self.rfile
                    try:
                        self.rfile = io.BytesIO(raw)
                        super().do_POST()
                    finally:
                        self.rfile = previous
                    return

                prompt = next(p["text"] for p in parts if p["type"] == "text")
                question = prompt.split("\n\n")[-1]
                if (
                    self.path != "/v1/chat/completions"
                    or self.headers.get("Authorization") != "Bearer only-local-test"
                    or body.get("max_tokens", body.get("max_completion_tokens")) != 2000
                ):
                    gate.errors.append("invalid vision request")
                gate.calls.append(question)
                if question == "rejected":
                    self.send_response(400)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(b'{"error":{"message":"vision rejected","type":"invalid_request_error"}}')
                    return
                if question == "slow":
                    gate.slow.set()
                    if not gate.release.wait(30):
                        gate.errors.append("vision request timed out")
                        return
                event = {
                    "id": f"answer-{question}",
                    "object": "chat.completion.chunk",
                    "created": 1,
                    "model": "child",
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": "  " if question == "empty" else f"answer {question}"},
                            "finish_reason": "stop",
                        }
                    ],
                }
                with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    self.wfile.write(f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n".encode())
                if question == "fast":
                    gate.fast.set()

        cli.model.RequestHandlerClass = Fixture


def picture(question: str) -> Call:
    return ("LookAt", {"file_path": "picture.png", "question": question})


def repeat(cli: Cli, gate: VisionGate) -> list[Result]:
    first: Call = ("Read", {"file_path": "target.txt", "limit": 1})
    reordered: Call = ("Read", {"limit": 1, "file_path": "target.txt"})
    changed: Call = ("Read", {"file_path": "target.txt", "limit": 2})
    sequence(cli, "a", [first, reordered])
    sequence(cli, "b", [first, reordered, changed])
    sequence(cli, "c", [first, reordered, first])
    sequence(cli, "d", [picture("count")] * 4)
    sequence(cli, "e", [first, reordered, ("Missing", {}), first, reordered, first])
    cli.model.add("complete")
    sid = cli.start("--wait", "--timeout", "20")
    cli.offline()
    rows = persisted(cli, sid)
    assert gate.calls == ["count", "count"]
    assert ("e-2", "error", "Tool Missing not exists") in rows
    assert [cid for cid, _, text in rows if "already in context" in text] == ["b-0", "b-1", "c-2", "d-2", "d-3", "e-5"]
    return rows


def overlap(cli: Cli, gate: VisionGate, *, cancel: bool = False) -> list[Result]:
    sequence(cli, "v", [picture("slow"), picture("fast"), ("Read", {"file_path": "target.txt", "limit": 1})])
    if not cancel:
        cli.model.add("complete")
    sid = cli.start()
    try:
        assert gate.slow.wait(8) and gate.fast.wait(8), gate.calls
        cli.json("brief", sid)
        assert not persisted(cli, sid), "later results must wait for the first"
        if cancel:
            cli.run("interrupt", sid)
    finally:
        gate.release.set()
    cli.offline()
    rows = persisted(cli, sid)
    assert [(cid, status) for cid, status, _ in rows] == [
        ("v-0", "aborted" if cancel else "success"),
        ("v-1", "success"),
        ("v-2", "success"),
    ]
    assert rows[1][2] == "answer fast" and "line one" in rows[2][2]
    if not cancel:
        assert rows[0][2] == "answer slow"
    return rows


def cancel(cli: Cli, gate: VisionGate) -> list[Result]:
    return overlap(cli, gate, cancel=True)


def barrier(cli: Cli, gate: VisionGate) -> list[Result]:
    files = ["first.txt", "second.txt"]
    calls = [picture("slow"), picture("slow"), picture("fast")]
    calls.extend(("Write", {"file_path": path, "content": path}) for path in files)
    calls.extend(("Read", {"file_path": path}) for path in files)
    sequence(cli, "group", calls)
    cli.model.add("complete")
    sid = cli.start()
    try:
        assert gate.slow.wait(8) and gate.fast.wait(8), gate.calls
        cli.json("brief", sid)
        assert sorted(gate.calls) == ["fast", "slow"], "only identical neighbors should wait"
        assert not any((cli.work / path).exists() for path in files)
        assert not persisted(cli, sid)
    finally:
        gate.release.set()
    cli.offline()
    assert sorted(gate.calls) == ["fast", "slow", "slow"]
    rows = persisted(cli, sid)
    assert [(cid, status) for cid, status, _ in rows] == [(f"group-{i}", "success") for i in range(len(calls))]
    for path, (_, _, text) in zip(files, rows[-2:], strict=True):
        assert (cli.work / path).read_text() == path and path in text
    return rows


def replaced_file(cli: Cli, gate: VisionGate) -> list[Result]:
    calls: list[Call] = [("Read", {"file_path": "target.txt", "limit": 1})] * 3
    sequence(cli, "before", calls)
    step = sequence(cli, "after", calls, hold=True)
    cli.model.add("complete")
    sid = cli.start()
    try:
        step.wait()
        (cli.work / "target.txt").write_text("line one\nline two changed\nline three\n")
    finally:
        step.release.set()
    cli.offline()
    rows = persisted(cli, sid)
    assert rows[0][2] == rows[3][2]
    assert [cid for cid, _, text in rows if "already in context" in text] == ["before-2", "after-2"]
    return rows


def fresh_turn(cli: Cli, gate: VisionGate) -> list[Result]:
    # Keep the same session and worker alive across both user requests.
    add_shell(cli)
    for turn in range(2):
        sequence(cli, f"turn-{turn}", [("Read", {"file_path": "target.txt", "limit": 1})] * 3)
        cli.model.add(f"done {turn}")
    sid = cli.start()
    try:
        idle = cli.until(sid, lambda row: row["state"] == "idle")
        assert idle["status"]["owned"]["active_shells"] == 1
        done = cli.json("send", sid, "another task", "--wait", "--timeout", "8", "--message-id", "next")
        assert done["output"] == "done 1"
    finally:
        (cli.work / "finish").touch()
    cli.offline()
    rows = [row for row in persisted(cli, sid) if row[0].startswith("turn-")]
    assert [status for _, status, _ in rows] == ["success", "success", "error"] * 2
    return rows


def failures(cli: Cli, gate: VisionGate) -> list[Result]:
    sequence(cli, "vision", [picture("rejected"), picture("empty"), picture("fast")])
    cli.model.add("complete")
    sid = cli.start("--wait", "--timeout", "20")
    cli.offline()
    assert sorted(gate.calls) == ["empty", "fast", "rejected"]
    rows = persisted(cli, sid)
    assert [status for _, status, _ in rows] == ["error", "error", "success"]
    assert "vision rejected" in rows[0][2] and "returned no text" in rows[1][2] and "answer fast" in rows[2][2]
    return rows


def mixed(cli: Cli, gate: VisionGate, *, cancel: bool = False) -> list[Result]:
    calls: list[Call] = [
        ("WebSearch", {"query": "slow-search"}),
        picture("slow"),
        ("WebSearch", {"query": "fast-search"}),
        ("WebFetch", {"url": "invalid"}),
        picture("fast"),
        ("Write", {"file_path": "later", "content": "after"}),
    ]
    sequence(cli, "mixed", calls)
    if not cancel:
        cli.model.add("complete")
    sid = cli.start()
    try:
        for event in [gate.slow, gate.fast, gate.search_slow, gate.search_fast]:
            assert event.wait(8), (gate.calls, persisted(cli, sid))
        cli.json("brief", sid)
        assert not persisted(cli, sid) and not (cli.work / "later").exists()
        if cancel:
            cli.run("interrupt", sid)
    finally:
        gate.release.set()
    cli.offline()
    assert (cli.work / "later").exists() != cancel
    rows = persisted(cli, sid)
    waiting = "aborted" if cancel else "success"
    assert [cid for cid, _, _ in rows] == [f"mixed-{i}" for i in range(len(calls))]
    assert [status for _, status, _ in rows] == [waiting, waiting, "success", "error", "success", waiting]
    assert "answer fast-search" in rows[2][2] and "Invalid URL" in rows[3][2]
    return rows


def mixed_cancel(cli: Cli, gate: VisionGate) -> list[Result]:
    return mixed(cli, gate, cancel=True)


def child_activity(cli: Cli, gate: VisionGate) -> list[Result]:
    cli.model.add("Agent", type="general-purpose", description="worker", prompt="child-task")
    parent = cli.model.add("done", hold=True)
    calls: list[Call] = [
        ("WebSearch", {"query": "slow-search"}),
        ("WebSearch", {"query": "fast-search"}),
        ("Read", {"file_path": "target.txt"}),
        ("Write", {"file_path": "later", "content": "after"}),
    ]
    sequence(cli, "child", calls, child=True)
    sid = cli.start()
    try:
        parent.wait()
        assert gate.search_slow.wait(8) and gate.search_fast.wait(8), gate.calls
        [agent] = cli.json("tasks", "list", sid)["tasks"]
        active = agent["activity"]
        assert active["phase"] == "executing_tools"
        assert [tool["call_id"] for tool in active["active_tools"]] == ["child-0", "child-1", "child-2"]
        [stopped] = cli.json("tasks", "stop", sid, agent["ref"]["task_id"])["tasks"]
        activity = stopped["activity"]
        assert activity["phase"] == "finished" and not activity["active_tools"]
        last = activity["last_tool"]
        assert (last["call_id"], last["name"], last["status"]) == ("child-3", "Write", "aborted")
        rows = persisted(cli, agent["ref"]["session_id"])
        assert [status for _, status, _ in rows] == ["aborted", "success", "success", "aborted"]
        assert last["output_preview"] == rows[-1][2]
    finally:
        gate.release.set()
        parent.release.set()
    cli.offline()
    assert not (cli.work / "later").exists()
    return rows


@pytest.mark.timeout(90)
@pytest.mark.parametrize(
    "case", [repeat, overlap, cancel, barrier, replaced_file, fresh_turn, failures, mixed, mixed_cancel, child_activity]
)
def test_sequence(tmp_path: Path, case: Callable[[Cli, VisionGate], list[Result]]) -> None:
    source = Path(os.getenv("KLAUDE_PROCESS_BINARY", ROOT / "build/klaude"))
    native = tmp_path / "klaude"
    shutil.copy(source, native)
    results: list[list[Result]] = []
    for impl, binary in [("python", None), ("blood", native)]:
        with isolated(tmp_path / impl, binary) as cli:
            gate = VisionGate(cli)
            rows = case(cli, gate)
            assert not gate.errors, gate.errors
            results.append(rows)
    assert results[0] == results[1]
