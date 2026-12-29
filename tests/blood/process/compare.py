"""Run with uv run --offline --no-sync pytest tests/blood/process/compare.py -q.

Set KLAUDE_PROCESS_BINARY to compare another native executable. No build is run.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
import time
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal

import pytest
import yaml
from tests.blood.process.fixture import ROOT, Cli, Step, add_shell, isolated, terminal

type Row = dict[str, Any]


@pytest.fixture(scope="session")
def native() -> Iterator[Path]:
    source = Path(os.getenv("KLAUDE_PROCESS_BINARY", ROOT / "build/klaude")).resolve(strict=True)
    with TemporaryDirectory(prefix="kproc-bin-") as temp:
        binary = Path(temp) / "klaude"
        shutil.copyfile(source, binary)
        binary.chmod(0o700)
        with binary.open("rb") as f:
            print("native sha256:", hashlib.file_digest(f, "sha256").hexdigest())
        yield binary


def check_result(cli: Cli, sid: str, answer: str) -> None:
    [row] = cli.json("wait", sid, "--timeout", "8")["sessions"]
    assert row["id"] == sid and row["state"] == "idle" and row["output"] == answer
    assert row["status"]["last_turn"]["result"] == "succeeded"
    cli.offline()
    assert cli.run("output", sid).stdout == answer + "\n"


def history(cli: Cli) -> Row:
    response = cli.model.add("结果", prefix="离线")
    done = cli.json("run", "首行", "--name", "demo", "--group", "batch", "--wait", "--timeout", "8", stdin="输入\n")
    sid = cli.owned(done["session_id"])
    assert "首行\\n\\n输入" in response.wait()
    assert done["id"] == sid and done["state"] == "idle" and done["output"] == "离线结果"
    cli.offline()
    assert cli.json("ps")["sessions"] == []
    [saved] = cli.json("ps", "--history", "--group", "batch", "--dir", str(cli.work))["sessions"]
    assert saved["id"] == sid and not saved["online"] and saved["unattended"]
    brief = cli.json("brief", "demo")
    [transcript] = cli.json("output", sid[:12], "--transcript")["sessions"]
    assert brief["id"] == transcript["id"] == sid
    assert cli.run("output", sid, "--turns", "1").stdout.strip() == transcript["output"]
    assert "last message:\n离线结果" in cli.run("brief", sid).stdout
    offline = cli.run("send", sid, "offline", code=1)
    assert "offline" in offline.stderr
    for row in (done, brief, transcript):
        usage = row["usage"]
        assert (usage["input_tokens"], usage["output_tokens"], usage["total_tokens"]) == (120, 24, 144)
        assert (usage["throughput_tps"] or 0) > 0
    return {
        "history": saved["user_messages"],
        "last_user": brief["last_user_message"],
        "last_assistant": brief["last_assistant_message"],
        "transcript": transcript["output"],
        "providers": [row["usage"]["provider"] for row in (done, brief, transcript)],
        "offline": offline.stderr.replace(sid, "SID"),
    }


def resume_model(cli: Cli) -> Row:
    path = cli.data / "klaude-config.yaml"
    config = yaml.safe_load(path.read_text())
    config["main_model"] = config["fast_model"] = config["compact_model"] = "alias"
    config["provider_list"][0]["model_list"][0]["model_name"] = "alias"
    path.write_text(yaml.safe_dump(config))
    first = cli.model.add("original reply")
    sid = cli.start()
    cli.offline()
    [meta] = (cli.data / "projects").glob(f"*/sessions/{sid}/meta.json")
    saved = json.loads(meta.read_text())
    assert not saved.get("model_config_name")
    saved["created_at"] = time.mktime(time.strptime("2001-02-03", "%Y-%m-%d"))
    meta.write_text(json.dumps(saved))
    config["main_model"] = "child"
    path.write_text(yaml.safe_dump(config))
    cli.model.steps["child"] = cli.model.steps["local"]
    resumed = cli.model.add("continued")
    with terminal(cli, sid):
        result = cli.json("send", sid, "continue", "--wait", "--timeout", "8")
        assert result["output"] == "continued"
    cli.offline()
    assert first.model_id == resumed.model_id == saved["model_name"] == "local"
    system = next(m["content"] for m in resumed.messages if m["role"] == "system")
    assert "Today's Date: 2001-02-03" in system
    assert str(resumed.messages).count("Current date is now ") == 1
    return {"selector": json.loads(meta.read_text())["model_config_name"]}


def follow(cli: Cli) -> Row:
    step = cli.model.add("第二段", prefix="首段", hold=True)
    timeout = cli.run("run", "stream", "--wait", "--timeout", "0", code=124)
    step.wait()
    [row] = cli.json("ps", "--state", "working")["sessions"]
    sid = cli.owned(row["id"])
    assert sid[:8] in timeout.stderr and not timeout.stdout
    streaming = cli.until(sid, lambda r: r.get("streaming_output") == step.prefix)
    output = cli.follow(sid, step)
    assert output == "首段第二段\n"
    check_result(cli, sid, output.strip())
    return {"timeout": timeout.stderr.replace(sid[:8], "ID"), "stream": output, "state": streaming["state"]}


def rejected(cli: Cli) -> Row:
    cli.model.rejection = "fixture rejected the prompt"
    done = cli.json("run", "failure", "--wait", "--timeout", "8", code=3)
    sid = cli.owned(done["session_id"])
    cli.offline()
    [saved] = cli.json("ps", "--history", "--state", "needs_you")["sessions"]
    assert done["state"] == saved["state"] == "needs_you" and saved["id"] == sid
    assert cli.model.rejection in cli.run("brief", sid).stdout
    quiet = cli.run("wait", sid, "--quiet", code=3)
    assert not quiet.stdout and not quiet.stderr
    for row in (done, saved):
        [attention] = row["status"]["attention"]
        assert attention["source_session_id"] == sid and cli.model.rejection in attention["message"]
        assert row["status"]["last_turn"].get("reason") is None
    return {
        "failure": saved["status"]["last_turn"]["result"],
        "code": saved["status"]["attention"][0]["code"],
        "detail": saved["status"]["attention"][0]["message"],
    }


def messages(cli: Cli) -> Row:
    first = cli.model.add("first", hold=True)
    second = cli.model.add("handled", hold=True)
    sid = cli.start()
    first.wait()
    [live] = cli.json("ps", "--group", "batch", "--state", "working")["sessions"]
    assert live["id"] == sid and live["online"] and "output" not in live
    assert cli.run("wait", sid, "--timeout", "0", "--quiet", code=124).stdout == ""
    opts = ("--from", "sender", "--message-id", "peer1", "--reply-to", "previous")
    receipt = cli.json("send", sid, "peer-data", *opts)
    assert receipt["session_id"] == receipt["target"] == sid and receipt["accepted"]
    assert receipt == cli.json("send", sid, "peer-data", *opts)
    collision = cli.run("send", sid, "conflict", *opts, code=1)
    queued = cli.json("brief", sid)
    first.release.set()
    request = second.wait()
    assert request.count("peer-data") == 1 and "conflict" not in str(second.messages[-1])
    # Retry after the message moved from the queue into history.
    retry = cli.run("send", sid, "peer-data", *opts, "--wait", "--timeout", "0", code=124)
    assert sid[:8] in retry.stderr
    second.release.set()
    check_result(cli, sid, "handled")
    transcript = cli.run("output", sid, "--transcript").stdout.replace(sid, "SID")
    assert transcript.count("peer-data") == 1 and "first" in transcript
    return {
        "receipt": {k: receipt[k] for k in ("mode", "message_id", "accepted")},
        "collision": collision.stderr,
        "pending": queued["pending"],
        "continuation": queued["status"]["continuation"],
        "transcript": transcript,
    }


def group(cli: Cli) -> Row:
    slow = cli.model.add("discarded", hold=True)
    fast = cli.model.add("fast result", child=True)
    first = cli.start()
    slow.wait()
    second = cli.owned(cli.run("run", "fast", "--agent", "finder", "--name", "fast", "--group", "batch").stdout.strip())
    fast.wait()
    [done] = cli.json("wait", "--group", "batch", "--any", "--timeout", "8")["sessions"]
    assert done["id"] == second and done["agent_type"] == "finder" and done["output"] == "fast result"
    timeout = cli.run("wait", "--group", "batch", "--timeout", "0", code=124)
    assert first[:8] in timeout.stderr and second[:8] not in timeout.stderr
    duplicate = cli.run("run", "duplicate", "--name", "demo", code=1)
    cli.run("interrupt", first)
    slow.release.set()
    cli.offline()
    status = cli.json("brief", first)["status"]
    assert status["last_turn"]["result"] == "interrupted" and status["control"]["paused"]
    offline = cli.run("unpause", first, code=1)
    return {
        "model": done["model"],
        "duplicate": duplicate.stderr,
        "timeout": timeout.stderr.replace(first[:8], "ID"),
        "offline": offline.stderr.replace(first, "SID"),
    }


def tasks(cli: Cli, sid: str) -> dict[str, Row]:
    rows = cli.json("tasks", "list", sid)["tasks"]
    for task in rows:
        assert task["ref"]["owner_session_id"] == sid
        if task["ref"]["kind"] == "agent":
            cli.owned(task["ref"]["session_id"], parent=sid)
        else:
            assert task["shell"]["session_id"] == sid and task["shell"]["work_dir"] == str(cli.work)
    return {t["ref"]["kind"]: t for t in rows}


def task_wait(cli: Cli, sid: str, tid: str, status: str) -> Row:
    running = status == "running"
    page = cli.json("tasks", "wait", sid, tid, "--timeout", "0" if running else "6", code=124 if running else 0)
    [item] = page["tasks"]
    assert item["ref"]["task_id"] == tid and item["status"] == status
    return page


def shell_environment(cli: Cli) -> Row:
    home = cli.data.parent
    (home / ".bash_profile").write_text("export FROM_PROFILE=login\n")
    hook = home / "bash hook"
    hook.write_text("export FROM_HOOK=loaded\n")
    cli.env.update(
        PROJECT_SETTING="中文 key=value",
        BASH_ENV=str(hook),
        PAGER="should-be-overridden",
        KLAUDE_SESSION_ID="parent",
        OSC7577_TOKEN="test-only",
    )
    cli.model.add(
        "Bash",
        command=(
            "printf '%s|%s|%s|%s|%s|%s' "
            '"$PROJECT_SETTING" "$FROM_PROFILE" "$FROM_HOOK" "$PAGER" "$KLAUDE_SESSION_ID" "${OSC7577_TOKEN-unset}"'
        ),
        description="Check inherited environment",
    )
    result = cli.model.add("done")
    sid = cli.start()
    result.wait()
    [output] = [m["content"] for m in result.messages if m["role"] == "tool"]
    assert output == f"中文 key=value|login|loaded|cat|{sid}|unset"
    cli.offline()
    return {"output": output.replace(sid, "SID")}


def shell_completion(cli: Cli) -> Row:
    add_shell(cli)
    active = cli.model.add("first", hold=True)
    report = cli.model.add("received shell result")
    sid = cli.start()
    active.wait()
    tid = tasks(cli, sid)["shell"]["ref"]["task_id"]
    task_wait(cli, sid, tid, "running")
    page = cli.json("tasks", "output", sid, tid, "--limit", "4")
    assert page["truncated"] and page["output"] == "甲乙" and page["next_offset"] == 6
    (cli.work / "finish").touch()
    result = task_wait(cli, sid, tid, "completed")
    assert result["output"] == "甲乙abc\ndone\n"
    assert cli.run("tasks", "output", sid, tid, "--offset", "6").stdout == "abc\ndone\n"
    active.release.set()
    cli.offline()
    final = cli.run("output", sid).stdout
    assert final == "received shell result\n", (final, cli.run("output", sid, "--transcript").stdout)
    assert "source=background_task" in report.wait() and tid in str(report.messages[-1])
    return {"output": result["output"], "offset": result["next_offset"], "final": final}


def idle_shell(cli: Cli) -> Row:
    add_shell(cli)
    cli.model.add("waiting with a shell")
    peer = cli.model.add("handled while idle")
    sid = cli.start()
    idle = cli.until(sid, lambda row: row["state"] == "idle")
    assert idle["status"]["owned"]["active_shells"] == 1
    tid = tasks(cli, sid)["shell"]["ref"]["task_id"]
    done = cli.json("send", sid, "still-live", "--wait", "--timeout", "8", "--message-id", "next")
    assert done["session_id"] == sid and done["output"] == "handled while idle"
    assert "still-live" in peer.wait()
    cli.run("interrupt", sid)
    paused = cli.json("brief", sid)
    assert paused["state"] == "idle" and paused["status"]["control"]["paused"]
    blocked = cli.json("send", sid, "after-idle", "--wait", "--timeout", "0", code=2)
    assert blocked["state"] == "needs_you"
    resumed = cli.model.add("handled after unpause")
    cli.run("unpause", sid)
    assert "after-idle" in resumed.wait()
    cli.until(sid, lambda row: row["state"] == "idle")
    (cli.work / "finish").touch()
    cli.offline()
    assert "source=background_task" not in cli.run("output", sid, "--transcript").stdout
    return {
        "mode": done["mode"],
        "blocked": blocked["status"]["continuation"],
        "final": cli.run("output", sid).stdout,
        "shell_in_input": tid in str(peer.messages[-1]),
    }


def interrupt(cli: Cli) -> Row:
    add_shell(cli)
    active = cli.model.add("discarded", hold=True)
    resumed = cli.model.add("resumed", hold=True)
    sid = cli.start()
    active.wait()
    tid = tasks(cli, sid)["shell"]["ref"]["task_id"]
    notice = cli.run("interrupt", sid).stdout
    active.release.set()
    paused = cli.json("brief", sid)
    assert paused["status"]["control"]["paused"] and paused["status"]["owned"]["active_shells"] == 1
    queued = cli.json("run", "--session", sid, "resume-me")
    assert queued["target"] == sid and queued["accepted"]
    [blocked] = cli.json("wait", sid, "--timeout", "0", code=2)["sessions"]
    assert blocked["state"] == "needs_you" and not resumed.arrived.is_set()
    assert not cli.json("unpause", sid)["status"]["control"]["paused"]
    assert "resume-me" in resumed.wait()
    cli.json("tasks", "stop", sid, tid)
    task_wait(cli, sid, tid, "stopped")
    resumed.release.set()
    check_result(cli, sid, "resumed")
    assert "discarded" not in cli.run("output", sid, "--transcript").stdout
    return {
        "interrupt": notice.replace(sid[:8], "ID"),
        "paused": paused["status"]["control"],
        "pending": blocked["pending"],
        "blocked": blocked["status"]["continuation"],
        "shell_in_input": tid in str(resumed.messages[-1]),
    }


def written_files(cli: Cli, *, result: Literal["succeeded", "interrupted", "failed"] = "succeeded") -> Row:
    write = cli.model.add("Write", file_path="done.txt", content="kept", hold=True)
    sid = cli.start()
    write.wait()
    if result == "failed":
        cli.model.rejection = "rejected after write"
        write.release.set()
    else:
        reply = cli.model.add("done", hold=True)
        write.release.set()
        reply.wait()
        if result == "interrupted":
            cli.run("interrupt", sid)
        reply.release.set()
    cli.offline()
    target = cli.work / "done.txt"
    assert target.read_text() == "kept"
    row = cli.json("brief", sid)
    assert row["status"]["last_turn"]["result"] == result
    assert row["file_change_summary"]["created_files"] == [str(target)]
    [path] = (cli.data / "projects").glob(f"*/sessions/{sid}/events.jsonl")
    events = [json.loads(line) for line in path.read_text().splitlines()]
    metadata = [e["data"] for e in events if e["type"] == "TaskMetadataItem"]
    assert [m["is_partial"] for m in metadata] == ([] if result == "failed" else [result == "interrupted"])
    summaries = [e["data"]["files"] for e in events if e["type"] == "TaskFileChangeSummaryEntry"]
    assert [[f["path"] for f in files] for files in summaries] == ([[str(target)]] if result == "succeeded" else [])
    return {"steps": [m["main_agent"]["step_count"] for m in metadata]}


def add_agent(cli: Cli) -> Step:
    cli.model.add("Agent", type="finder", description="child work", prompt="child-task")
    return cli.model.add("interim", child=True, hold=True)


def child_model(cli: Cli, *, role: str | list[str], expected: str, override: str = "") -> Row:
    path = cli.data / "klaude-config.yaml"
    config = yaml.safe_load(path.read_text())
    provider = config["provider_list"][0]
    child = provider["model_list"][1]
    other = {**child, "model_id": "other-child"}
    config["provider_list"].insert(0, {**provider, "provider_name": "other", "model_list": [other]})
    # Distinguish the default fallback from the parent's explicit model.
    provider["model_list"].append({**child, "model_name": "default", "model_id": "default-id"})
    config["main_model"] = "default@fixture"
    config["sub_agent_models"]["finder"] = role
    path.write_text(yaml.safe_dump(config))
    cli.model.steps["other-child"] = cli.model.steps["default-id"] = cli.model.steps["child"]
    args: Row = {"model": override} if override else {}
    parent = cli.model.add("Agent", type="finder", description="child work", prompt="child-task", **args)
    request = cli.model.add("child-report", child=True, hold=True)
    cli.model.add("waiting")
    wake = cli.model.add("received")
    sid = cli.start("-m", "local@fixture")
    state = cli.until(sid, lambda r: r["status"]["execution"] == "waiting_agents" or r["state"] != "working")
    assert state["status"]["execution"] == "waiting_agents", state
    assert "child-task" in request.wait()
    cid = tasks(cli, sid)["agent"]["ref"]["session_id"]
    request.release.set()
    assert "child-report" in wake.wait()
    cli.offline()
    row = cli.json("brief", cid)
    assert row["status"]["last_turn"]["result"] == "succeeded"
    assert parent.model_id == wake.model_id == "local"
    assert request.model_id == expected
    assert row["usage"]["provider"] == ("other" if expected == "other-child" else "fixture")
    return {"model": row["model"], "output": row["output"]}


def interrupt_waiting_parent(cli: Cli, *, shell: bool) -> str:
    child = add_agent(cli)
    if shell:
        add_shell(cli)
    cli.model.add("root waiting")
    sid = cli.start()
    child.wait()
    cli.until(sid, lambda row: row["status"]["execution"] == "waiting_agents")
    cli.run("interrupt", sid)
    paused = cli.json("brief", sid)
    assert paused["state"] == "needs_you" and not paused["pending"]
    assert paused["status"]["control"] == {"paused": True, "reason": "user_interrupt"}
    assert paused["status"]["last_turn"]["result"] == "succeeded"
    assert paused["status"]["continuation"]["triggers"] == ["agent_result"]
    assert tasks(cli, sid)["agent"]["status"] == "running"
    child.release.set()
    return sid


def interrupt_wait(cli: Cli) -> Row:
    sid = interrupt_waiting_parent(cli, shell=False)
    cli.offline()
    row = cli.json("brief", sid)
    assert row["state"] == "idle" and row["status"]["control"]["paused"]
    assert row["output"] == "root waiting"
    return {"control": row["status"]["control"], "continuation": row["status"]["continuation"]}


def unpause_report(cli: Cli) -> Row:
    # The shell keeps the process online after the child finishes.
    sid = interrupt_waiting_parent(cli, shell=True)
    live = tasks(cli, sid)
    done = task_wait(cli, sid, live["agent"]["ref"]["task_id"], "completed")
    assert done["output"] == "interim"
    paused = cli.json("brief", sid)
    assert paused["state"] == "needs_you" and not paused["pending"]
    wake = cli.model.add("got report", hold=True)
    assert not cli.json("unpause", sid)["status"]["control"]["paused"]
    assert wake.wait().count("interim") == 1
    cli.json("tasks", "stop", sid, live["shell"]["ref"]["task_id"])
    wake.release.set()
    check_result(cli, sid, "got report")
    return {"blocked": paused["status"]["continuation"], "owned": paused["status"]["owned"]}


def hints_after_report(cli: Cli) -> Row:
    child = add_agent(cli)
    cli.model.add("parent finished")
    wake = cli.model.add("report acknowledged", hold=True)
    followup = cli.model.add("separate child turn", child=True, hold=True)
    sid = cli.start()
    child.wait()
    waiting = cli.until(sid, lambda row: row["status"]["execution"] == "waiting_agents" and bool(row["title"]))
    assert waiting["title"] == "进程 — 回归"
    cid = tasks(cli, sid)["agent"]["ref"]["session_id"]
    child.release.set()
    wake.wait()
    # Keep the process alive while the root's post-turn suggestion is saved.
    cli.json("send", cid, "separate turn", "--message-id", "hold-worker")
    followup.wait()
    wake.release.set()
    cli.until(sid, lambda row: row["state"] == "idle")
    [events] = (cli.data / "projects").glob(f"*/sessions/{sid}/events.jsonl")
    deadline = time.monotonic() + 5
    while "PromptSuggestionEntry" not in events.read_text():
        assert time.monotonic() < deadline, cli.model.hints
        time.sleep(0.05)
    followup.release.set()
    cli.offline()
    entries = [json.loads(line) for line in events.read_text().splitlines()]
    suggestions = [item["data"]["text"] for item in entries if item["type"] == "PromptSuggestionEntry"]
    assert suggestions == ["再检查一次后台任务"]
    assert "再检查一次后台任务" not in cli.run("output", sid, "--transcript").stdout
    return {"title": cli.json("brief", sid)["title"], "calls": cli.model.hints, "suggestions": suggestions}


def coalesced_reports(cli: Cli) -> Row:
    first = cli.model.add("Agent", type="finder", description="A", prompt="first task")
    second = Step("Agent", "", type="finder", description="B", prompt="second task")
    tool = second.delta["tool_calls"][0]
    tool.update(index=1, id="second-agent")
    first.delta["tool_calls"].append(tool)
    children = [cli.model.add(answer, child=True, hold=True) for answer in ("report-A", "report-B")]
    cli.model.add("waiting")
    wake = cli.model.add("both received", hold=True)
    sid = cli.start()
    for child in children:
        child.wait()
    cli.until(sid, lambda row: row["status"]["execution"] == "waiting_agents")
    children[0].release.set()
    assert not wake.arrived.wait(0.25)
    children[1].release.set()
    text = wake.wait()
    wake.release.set()
    assert text.count("report-A") == text.count("report-B") == 1
    check_result(cli, sid, "both received")
    return {"reports": 2}


def sleep_guard(cli: Cli) -> Row:
    if sys.platform != "darwin":
        pytest.skip("macOS sleep assertion")
    home = cli.data.parent
    program = home / "caffeinate"
    program.write_text('#!/bin/sh\nprintf "%s\\n" "$$ $*" > "$0.started"\nexec /bin/sleep 30\n')
    program.chmod(0o700)
    cli.env["PATH"] = f"{home}:" + cli.env["PATH"]
    running = cli.model.add("done", hold=True)
    sid = cli.start()
    running.wait()
    marker = home / "caffeinate.started"
    deadline = time.monotonic() + 8
    while not marker.exists() or not marker.stat().st_size:
        assert time.monotonic() < deadline, "sleep guard never started"
        time.sleep(0.05)
    pid, *args = marker.read_text().split()
    assert args == ["-i", "-s", "-t", "300"]
    os.kill(int(pid), 0)
    running.release.set()
    check_result(cli, sid, "done")
    for _ in range(40):
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            return {"args": args}
        time.sleep(0.05)
    raise AssertionError("caffeinate remained after worker exit")


def agent_completion(cli: Cli) -> Row:
    child = add_agent(cli)
    updated = cli.model.add("child-report", child=True, hold=True)
    followup = cli.model.add("new child answer", child=True)
    cli.model.add("parent finished")
    wake = cli.model.add("report acknowledged", hold=True)
    sid = cli.start()
    assert "child-task" in child.wait()
    waiting = cli.until(sid, lambda row: row["status"]["execution"] == "waiting_agents")
    assert waiting["output"] == "parent finished" and waiting["status"]["owned"]["active_agents"] == 1
    agent = tasks(cli, sid)["agent"]
    tid, cid = agent["ref"]["task_id"], agent["ref"]["session_id"]
    assert [s["id"] for s in cli.json("ps")["sessions"]] == [sid]
    root, sub = cli.json("ps", "--tree")["sessions"]
    assert root["id"] == sub["parent_session_id"] == sid and sub["id"] == cid
    assert cli.json("brief", cid)["agent_type"] == "finder"
    task_wait(cli, sid, tid, "running")
    receipt = cli.json("send", cid, "new-evidence", "--message-id", "child-update")
    assert receipt["target"] == cid and receipt["accepted"]
    child.release.set()
    assert updated.wait().count("new-evidence") == 1
    updated.release.set()
    assert wake.wait().count("child-report") == 1
    completed = task_wait(cli, sid, tid, "completed")
    tree = cli.json("ps", "--tree")["sessions"]
    assert [row["id"] for row in tree] == [sid, cid]
    # The idle child is addressable. Its completed task still describes the original run.
    reply = cli.json("send", cid, "follow-up", "--message-id", "after", "--wait", "--timeout", "8")
    assert reply["output"] == "new child answer" and "follow-up" in str(followup.messages[-1])
    assert completed["output"] == cli.json("tasks", "output", sid, tid)["output"] == "child-report"
    wake.release.set()
    check_result(cli, sid, "report acknowledged")
    assert cli.run("output", cid).stdout == "new child answer\n"
    assert [s["id"] for s in cli.json("ps", "--history", "--tree")["sessions"]] == [sid, cid]
    transcript = cli.run("output", sid, "--transcript").stdout
    assert transcript.count("source=background_task") == 1 and transcript.count("child-report") == 1
    return {
        "pending": waiting["pending"],
        "ps_pending": root["pending"],
        "child_model": sub["model"],
        "tree": [row["state"] for row in tree],
        "batch_size": agent.get("parent_tool_batch_size"),
        "transcript": transcript.replace(cid, "CHILD").replace(tid, "TASK"),
    }


def stop_children(cli: Cli) -> Row:
    child = add_agent(cli)
    add_shell(cli)
    parent = cli.model.add("root survived", hold=True)
    sid = cli.start()
    child.wait()
    parent.wait()
    live = tasks(cli, sid)
    agent_id = live["agent"]["ref"]["task_id"]
    shell_id = live["shell"]["ref"]["task_id"]
    before = cli.json("brief", sid)["status"]["owned"]
    assert before == {"active_agents": 1, "active_shells": 1}
    stop = cli.json("stop", sid, "--children")
    stopped = task_wait(cli, sid, agent_id, "stopped")
    child.release.set()
    assert stopped["tasks"][0]["expected_stop"]
    task_wait(cli, sid, shell_id, "running")
    tree = cli.json("ps", "--tree")["sessions"]
    assert tree[0]["id"] == sid and tree[0]["status"]["owned"] == {"active_agents": 0, "active_shells": 1}
    cli.json("tasks", "stop", sid, shell_id)
    task_wait(cli, sid, shell_id, "stopped")
    parent.release.set()
    check_result(cli, sid, "root survived")
    return {
        "stop_owned": stop["status"]["owned"],
        "tree": [row["state"] for row in tree],
        "agent_output": stopped["output"],
    }


def stop_last_agent(cli: Cli) -> Row:
    child = add_agent(cli)
    parent = cli.model.add("discarded", hold=True)
    sid = cli.start()
    child.wait()
    parent.wait()
    agent = tasks(cli, sid)["agent"]
    cli.run("interrupt", sid)
    parent.release.set()
    paused = cli.json("brief", sid)
    assert paused["state"] == "needs_you" and paused["status"]["control"]["paused"]
    assert tasks(cli, sid)["agent"]["status"] == "running"
    # This RPC must get its reply before the now-settled worker exits.
    [stopped] = cli.json("tasks", "stop", sid, agent["ref"]["task_id"])["tasks"]
    assert stopped["status"] == "stopped" and stopped["expected_stop"]
    child.release.set()
    cli.offline()
    root = cli.json("brief", sid)
    sub = cli.json("brief", agent["ref"]["session_id"])
    assert root["state"] == "idle" and root["output"] == ""
    return {
        "blocked": paused["status"]["continuation"],
        "root": root["status"]["last_turn"]["result"],
        "child": sub["status"]["last_turn"]["result"],
        "reason": sub["status"]["last_turn"]["reason"],
    }


def stop_last_shell(cli: Cli) -> Row:
    add_shell(cli)
    cli.model.add("done with a background shell")
    sid = cli.start()
    cli.until(sid, lambda row: row["state"] == "idle")
    tid = tasks(cli, sid)["shell"]["ref"]["task_id"]
    listing = cli.run("tasks", "list", sid).stdout
    assert listing == f"{tid} shell running held shell\n"
    [stopped] = cli.json("tasks", "stop", sid, tid)["tasks"]
    assert stopped["status"] == "stopped" and stopped["expected_stop"]
    cli.offline()
    return {"output": cli.run("output", sid).stdout, "status": stopped["shell"]["status"]}


@pytest.mark.timeout(90)
@pytest.mark.parametrize(
    "scenario",
    [
        history,
        resume_model,
        follow,
        rejected,
        messages,
        group,
        shell_environment,
        shell_completion,
        idle_shell,
        interrupt,
        written_files,
        pytest.param(partial(written_files, result="interrupted"), id="interrupt_after_write"),
        pytest.param(partial(written_files, result="failed"), id="fail_after_write"),
        interrupt_wait,
        unpause_report,
        agent_completion,
        pytest.param(partial(child_model, role="child", expected="child"), id="child_provider"),
        pytest.param(partial(child_model, role=["child", "local"], expected="child"), id="child_role_chain"),
        pytest.param(
            partial(child_model, role="child", override="child@other", expected="other-child"), id="child_pinned"
        ),
        pytest.param(partial(child_model, role="gone@nowhere", expected="default-id"), id="child_missing_role"),
        coalesced_reports,
        sleep_guard,
        hints_after_report,
        stop_children,
        stop_last_agent,
        stop_last_shell,
    ],
)
def test_process(native: Path, scenario: Callable[[Cli], Row]) -> None:
    with TemporaryDirectory(prefix="kproc-") as temp:
        with isolated(Path(temp) / "python", None) as reference:
            expected = scenario(reference)
        with isolated(Path(temp) / "blood", native) as candidate:
            actual = scenario(candidate)
        assert actual == expected
