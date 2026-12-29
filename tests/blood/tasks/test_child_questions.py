"""Compare parent and child interaction routing in both unmodified CLI programs."""

from __future__ import annotations

import asyncio
import io
import json
import os
import time
from pathlib import Path

import pytest
from tests.blood.process.fixture import Cli, Handler, isolated, question, terminal
from tests.blood.tasks.native import build_probe

from klaude_code.app.peer_endpoint import EndpointRecord, call_endpoint


def trace_tools(cli: Cli) -> list[tuple[str, bool]]:
    seen: list[tuple[str, bool]] = []

    class Track(Handler):
        def do_POST(self) -> None:
            raw = self.rfile.read(int(self.headers["Content-Length"]))
            body = json.loads(raw)
            if body.get("tools") and "[SUGGESTION MODE:" not in str(body["messages"][-1]):
                tools = {tool["function"]["name"] for tool in body["tools"]}
                seen.append((body["model"], "AskUserQuestion" in tools))
            self.rfile = io.BytesIO(raw)
            super().do_POST()

    cli.model.RequestHandlerClass = Track
    return seen


def check_question(cli: Cli, screen: bytearray, sid: str, child: str, prompt: str, *, active: bool) -> str:
    row = cli.until(sid, lambda r: r["state"] == "needs_you")
    request = row["pending_request"]
    assert request["prompt"] == prompt and request["source_session_id"] == child
    assert request == cli.json("brief", child)["pending_request"]
    assert row["status"]["execution"] == ("waiting_agents" if active else "none")
    assert row["status"]["owned"]["active_agents"] == int(active)
    assert row["pending"] == active
    rid = request["request_id"]
    assert row["status"]["attention"] == [
        {"kind": "needs_input", "code": "tool", "source_session_id": child, "request_id": rid, "message": None}
    ]
    states = {s["id"]: s["state"] for s in cli.json("ps", "--tree")["sessions"]}
    assert states[child] == states[sid] == "needs_you"
    deadline = time.monotonic() + 4
    while prompt.encode() not in screen:
        assert time.monotonic() < deadline, screen[-1000:]
        time.sleep(0.02)
    return rid


def check_two_requests(cli: Cli, endpoint: EndpointRecord, sid: str, child: str) -> None:
    # Registration order wins even if the child asks first.
    cli.until(child, lambda r: r["state"] == "idle")
    cli.model.add("AskUserQuestion", child=True, questions=question("Child follow-up?"))
    cli.model.add("AskUserQuestion", questions=question("Parent follow-up?"))
    child_done = cli.model.add("child finished", child=True)
    parent_done = cli.model.add("parent finished")
    cli.json("send", child, "ask first")
    rid = cli.until(sid, lambda r: r["state"] == "needs_you")["pending_request"]["request_id"]
    cli.json("send", sid, "ask next")
    both = cli.until(sid, lambda r: len(r["status"]["attention"]) == 2)
    assert [r["source_session_id"] for r in both["status"]["attention"]] == [sid, child]
    assert both["pending_request"]["prompt"] == "Parent follow-up?"
    request = {"request_id": rid, "action": "text", "text": " custom "}
    result = asyncio.run(call_endpoint(endpoint, "respond", session_id=sid, response=request))
    assert result["id"] == sid and result["pending_request"] == both["pending_request"]
    child_done.wait()
    assert child_done.messages[-1]["content"] == "Question: Child follow-up?\nAnswer: Other: custom"
    cli.json("respond", sid, "--option", "1")
    parent_done.wait()
    assert parent_done.messages[-1]["content"] == "Question: Parent follow-up?\nAnswer: Red: Warm"
    cli.until(sid, lambda r: r["state"] == "idle")


def check_peer_limit(cli: Cli, sid: str, child: str) -> None:
    cli.until(child, lambda r: r["state"] == "idle")
    for i in range(4):
        step = cli.model.add("ack", child=True)
        cli.json("send", child, f"external {i}")
        assert f"external {i}" in step.wait()
        cli.until(child, lambda r: r["state"] == "idle")
    for i in range(4):
        cli.model.add("MessagePeer", target=child, body=f"agent {i}")
        sender = cli.model.add("sent")
        recipient = cli.model.add("received", child=True) if i < 3 else None
        cli.json("send", sid, f"send message {i}")
        sender.wait()
        assert "Accepted: true" in str(sender.messages[-1])
        cli.until(sid, lambda r: r["state"] == "idle")
        if recipient is not None:
            assert f"agent {i}" in recipient.wait()
            cli.until(child, lambda r: r["state"] == "idle")
    capped = cli.until(child, lambda r: r["state"] == "needs_you")
    assert capped["status"]["continuation"] == {
        "automatic": False,
        "triggers": ["queue"],
        "blocked_by": ["peer_turn_limit"],
    }
    mixed = cli.model.add("combined", child=True)
    cli.json("send", child, "external after limit")
    messages = mixed.wait()
    assert "agent 3" in messages and "external after limit" in messages
    cli.until(child, lambda r: r["state"] == "idle")


def check_decline(cli: Cli, sid: str) -> None:
    cli.model.add("Agent", type="general-purpose", model="child", prompt="ask once", description="decline")
    cli.model.add("until next time")
    ask = cli.model.add("AskUserQuestion", child=True, hold=True, questions=question("Decline this?"))
    cli.json("send", sid, "one more question")
    ask.wait()
    cli.until(sid, lambda r: r["status"]["execution"] == "waiting_agents")
    ask.release.set()
    request = cli.until(sid, lambda r: r["state"] == "needs_you")["pending_request"]
    cli.json("respond", sid, "--deny")
    child = cli.until(request["source_session_id"], lambda r: r["state"] == "idle")
    status = child["status"]
    assert status["last_turn"]["result"] == "interrupted"
    assert status["last_turn"]["reason"] == "input_cancelled" and not status["control"]["paused"]
    cli.until(sid, lambda r: r["state"] == "idle")
    [task] = [t for t in cli.json("tasks", "list", sid)["tasks"] if t["ref"]["session_id"] == child["id"]]
    assert task["status"] == "stopped" and task["expected_stop"] and task["result"]["error"]
    path = next((cli.data / "projects").glob(f"*/sessions/{child['id']}/events.jsonl"))
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert events[-1]["type"] == "TaskMetadataItem" and events[-1]["data"]["is_partial"]
    assert events[-2]["data"]["output_text"] == "Question: Decline this?\nAnswer: (User declined to answer questions)"
    cli.model.add("AskUserQuestion", child=True, questions=question("Stop this?"))
    cli.json("send", child["id"], "new input after declining")
    cli.until(sid, lambda r: r["state"] == "needs_you")
    cli.json("stop", sid, "--children")
    stopped = cli.until(child["id"], lambda r: r["state"] == "idle")
    assert stopped["status"]["last_turn"]["reason"] == "user_interrupt"
    assert not cli.json("brief", sid).get("pending_request")
    assert "no pending interaction request" in cli.run("respond", sid, "--deny", code=1).stderr


def scenario(cli: Cli) -> None:
    seen = trace_tools(cli)
    cli.model.add("Agent", type="general-purpose", model="child", prompt="unattended", description="prior")
    cli.model.add("prior parent")
    previous = cli.model.add("prior child", child=True, hold=True)
    prior = cli.model.add("prior answer")
    sid = cli.start()
    previous.wait()
    cli.until(sid, lambda r: r["status"]["execution"] == "waiting_agents")
    previous.release.set()
    prior.wait()
    cli.offline()
    assert set(seen) == {("local", False), ("child", False)}
    with terminal(cli, sid) as (master, screen):
        cli.model.add("Agent", type="general-purpose", model="child", prompt="ask the user", description="ask")
        cli.model.add("parent returned")
        ask = cli.model.add("AskUserQuestion", child=True, hold=True, questions=question("Choose a color?"))
        done = cli.model.add("child answered", child=True)
        report = cli.model.add("parent knows")
        cli.json("send", sid, "start")
        ask.wait()
        cli.until(sid, lambda r: r["status"]["execution"] == "waiting_agents")
        assert ("child", True) in seen and ("local", True) in seen
        [child] = [s["id"] for s in cli.json("ps", "--tree")["sessions"] if s.get("parent_session_id") == sid]
        ask.release.set()
        rid = check_question(cli, screen, sid, child, "Choose a color?", active=True)
        endpoint = EndpointRecord.model_validate(next(cli.records()))
        for stale in ("stale", ""):
            with pytest.raises(ValueError, match="Pending interaction request not found"):
                asyncio.run(
                    call_endpoint(endpoint, "respond", session_id=sid, response={"request_id": stale, "action": "deny"})
                )
        for flag, value, error in (
            ("--option", "3", "option out of range (1-2)"),
            ("--option", "0", "--option requires a 1-based option number"),
            ("--text", "  ", "--text requires a non-empty answer"),
        ):
            assert error in cli.run("respond", sid, flag, value, code=1).stderr
        assert cli.json("brief", sid)["pending_request"]["request_id"] == rid
        assert cli.json("respond", sid, "--option", "2")["id"] == sid
        done.wait()
        assert done.messages[-1]["content"] == "Question: Choose a color?\nAnswer: Blue: Cool"
        report.wait()
        assert "child answered" in str(report.messages)
        cli.until(sid, lambda r: r["state"] == "idle")
        later = cli.model.add("AskUserQuestion", child=True, questions=question("Another color?"))
        answer = cli.model.add("child done", child=True)
        cli.json("send", child, "independent question")
        later.wait()
        assert check_question(cli, screen, sid, child, "Another color?", active=False) != rid
        os.write(master, b"\r")
        answer.wait()
        assert answer.messages[-1]["content"] == "Question: Another color?\nAnswer: Red: Warm"
        cli.until(sid, lambda r: r["state"] == "idle")
        check_two_requests(cli, endpoint, sid, child)
        check_peer_limit(cli, sid, child)
        check_decline(cli, sid)


@pytest.mark.timeout(120)
def test_parent_routes_child_questions_after_resume_and_while_idle(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    native = build_probe(tmp_path_factory, "cli")
    for name, binary in (("python", None), ("blood", native)):
        with isolated(tmp_path / name, binary) as cli:
            scenario(cli)
