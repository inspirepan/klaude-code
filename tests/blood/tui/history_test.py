"""Exercise the Python and native resume pickers with the same isolated PTY fixtures."""

from __future__ import annotations

import json
import os
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from tests.blood.diagnostics.check import read_until
from tests.blood.entry.compare_entry import exit_terminal, save, terminal
from tests.blood.process.fixture import ROOT, Cli, isolated

from klaude_code.app.session_lease import SessionLease
from klaude_code.protocol import message
from klaude_code.session.codec import encode_jsonl_line


@pytest.fixture(params=["python", "blood"])
def cli(request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Cli]:
    binary = Path(os.getenv("KLAUDE_PROCESS_BINARY", ROOT / "build/klaude")).resolve()
    with isolated(tmp_path, binary if request.param == "blood" else None) as app:
        app.env["TZ"] = "Asia/Shanghai"
        monkeypatch.setattr(Path, "home", lambda: app.data.parent)
        yield app
        assert not app.model.hints


def reply(text: str) -> str:
    return encode_jsonl_line(
        message.AssistantMessage(parts=[message.ThinkingTextPart(text="hidden-thought"), message.TextPart(text=text)])
    )


def test_resume_shows_only_local_nonempty_roots_and_public_previews(cli: Cli) -> None:
    now = datetime.now(ZoneInfo(cli.env["TZ"])).replace(hour=8, minute=15)
    for sid, fields in [
        ("empty", {}),
        ("archived", {"archived": True, "messages_count": 1}),
        ("child", {"parent_session_id": "main", "messages_count": 1}),
        ("another", {"work_dir": str(cli.work.parent), "messages_count": 1}),
    ]:
        save(cli, sid, title=f"hidden-{sid}", updated_at=now.timestamp() + 1, **fields)
    main = save(cli, "main", title="历史标题", updated_at=now.timestamp(), user_messages=["last input"])
    tool = message.ToolCallPart(call_id="x", tool_name="Read", arguments_json="{}")
    (main / "events.jsonl").write_text(
        "x" * 140_000
        + "\n"
        + reply("latest answer")
        + encode_jsonl_line(message.AssistantMessage(parts=[tool]))
        + reply("half-written").rstrip()
    )
    bash = save(cli, "bash", title="shell", updated_at=now.timestamp() - 1)
    command = "<bash-input>cat &lt; input &amp;&amp; echo ok</bash-input>\n<bash-stdout>leak-output" + "&amp;" * 27_000
    (bash / "events.jsonl").write_text(
        encode_jsonl_line(
            message.UserMessage(source="bash_mode", parts=message.text_parts_from_str(command + "</bash-stdout>"))
        )
    )
    draft = save(cli, "draft", title="unsent", updated_at=now.timestamp() - 2)
    draft_file = draft.parents[1] / "input/drafts/draft.txt"
    draft_file.parent.mkdir(parents=True)
    draft_file.write_text("draft body")
    save(cli, "queued", title="pending", updated_at=now.timestamp() - 3, headless_queued_turn={"input": {"text": "q"}})
    fork = save(cli, "fork", title="forked", updated_at=now.timestamp() - 4)
    (fork / "events.jsonl").write_text('{"type":"ForkSummaryEntry","data":{}}\n')
    old = save(cli, "old", updated_at=(now - timedelta(days=1)).timestamp(), user_messages=["fallback user", " "])
    (old / "events.jsonl").write_text(reply("discarded") + '{"type":"RewindEntry","data":{}}\n')
    before = {path: path.read_bytes() for path in cli.data.glob("projects/*/sessions/*/meta.json")}
    with terminal(cli, "-r") as (fd, proc):
        frame = read_until(fd, "fallback user").decode()
        for text in [
            "Today",
            "历史标题",
            "08:15",
            "latest answer",
            "!cat < input && echo ok",
            "unsent",
            "pending",
            "forked",
            "Yesterday",
        ]:
            assert text in frame, frame
        for text in ["hidden-", "leak-output", "draft body", "half-written", "discarded"]:
            assert text not in frame, frame
        os.write(fd, b"leak-output")
        read_until(fd, "(no match)")
        exit_terminal(fd, proc, b"\x03")
    assert not (cli.data / "run/sessions").exists()
    assert all(path.read_bytes() == original for path, original in before.items())
    for sid in ["empty", "another"]:
        assert "requires a TTY" in cli.run("-r", sid, code=2).stdout


def test_resume_rechecks_lease_and_refreshes_searchable_preview(cli: Cli) -> None:
    sid = "deadbeef12345678"
    session = save(cli, sid, title="Locked session", user_messages=["Original input"], updated_at=5)
    save(cli, "idle", title="Other session", user_messages=["Other input"])
    log = session / "events.jsonl"
    log.write_text(reply("originalA"))
    meta = session / "meta.json"
    before = meta.read_bytes()
    with terminal(cli, "--resume") as (fd, proc):
        read_until(fd, "Other input")
        lease = SessionLease(sid)
        try:
            os.write(fd, b"\r")
            read_until(fd, "already open")
            assert "already open" in cli.run("-r", sid[:10], code=1).stdout
            stamp = log.stat()
            log.write_text(log.read_text().replace("originalA", "new-value"))
            os.utime(log, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
            read_until(fd, "new-value")
            os.write(fd, b"NEW\r")
            read_until(fd, "NEW")
            assert meta.read_bytes() == before
        finally:
            lease.close()
        read_until(fd, sid[:8])
        os.write(fd, b"\t")
        read_until(fd, "❯")
        assert SessionLease.is_active(sid)
        exit_terminal(fd, proc, b"\x04\r")
    assert not {"active", "preview"} & json.loads(meta.read_text()).keys()
