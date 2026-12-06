from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from klaude_code.cli import cost_cmd, headless_cmd, process_client
from klaude_code.cli.headless_cmd import (
    EXIT_FAILED,
    EXIT_WAITING_INPUT,
    _exit_code_for_rows,  # pyright: ignore[reportPrivateUsage]
    _pending_request_lines,  # pyright: ignore[reportPrivateUsage]
    _poll_until_settled,  # pyright: ignore[reportPrivateUsage]
    _short_id,  # pyright: ignore[reportPrivateUsage]
    _shorten,  # pyright: ignore[reportPrivateUsage]
    _split_targets,  # pyright: ignore[reportPrivateUsage]
    _watch_ps_rows,  # pyright: ignore[reportPrivateUsage]
)
from klaude_code.config import Config
from klaude_code.config import loader as config_loader
from klaude_code.config.config import ModelConfig, ProviderConfig
from klaude_code.protocol.llm_param import LLMClientProtocol
from klaude_code.session import Session


def test_split_targets_mixes_spaces_and_commas() -> None:
    assert _split_targets(["a3f2,9b01", "fix-tests"]) == ["a3f2", "9b01", "fix-tests"]
    assert _split_targets(["a, b ,", ""]) == ["a", "b"]


def test_exit_code_severity_order() -> None:
    idle = {"state": "idle", "status": {"last_turn": {"result": "failed"}}}
    question = {"state": "needs_you", "status": {"attention": [{"kind": "needs_input"}]}}
    paused = {"state": "needs_you", "status": {"attention": [{"kind": "paused"}]}}
    error = {"state": "needs_you", "status": {"attention": [{"kind": "error"}]}}
    assert _exit_code_for_rows([idle]) == 0
    assert _exit_code_for_rows([idle, question, paused]) == EXIT_WAITING_INPUT
    assert _exit_code_for_rows([question, error]) == EXIT_FAILED


def test_attention_is_settled_even_with_parallel_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {
        "state": "needs_you",
        "pending": True,
        "status": {"execution": "running", "attention": [{"kind": "needs_input"}]},
    }
    monkeypatch.setattr(headless_cmd, "_fetch_rows", lambda _targets, _group: [row])

    rows, timed_out = _poll_until_settled(["session"], None, timeout=0)

    assert rows == [row]
    assert timed_out is False
    assert _exit_code_for_rows(rows) == EXIT_WAITING_INPUT


def test_idle_does_not_wait_for_blocked_backlog(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"state": "idle", "pending": True, "status": {"continuation": {"automatic": False}}}
    monkeypatch.setattr(headless_cmd, "_fetch_rows", lambda _targets, _group: [row])

    rows, timed_out = _poll_until_settled(["session"], None, timeout=0)

    assert rows == [row]
    assert timed_out is False


def test_wait_keeps_waiting_for_admitted_agent_results(monkeypatch: pytest.MonkeyPatch) -> None:
    row = {"state": "working", "status": {"execution": "waiting_agents"}}
    monkeypatch.setattr(headless_cmd, "_fetch_rows", lambda _targets, _group: [row])

    rows, timed_out = _poll_until_settled(["session"], None, timeout=0)

    assert rows == [row]
    assert timed_out is True


def test_shorten_and_short_id() -> None:
    assert _shorten("word " * 40, 20).endswith("…")
    assert len(_shorten("word " * 40, 20)) == 20
    assert _short_id("abcdef1234567890") == "abcdef12"


def test_pending_request_lines_with_options() -> None:
    lines = _pending_request_lines(
        {
            "type": "question",
            "prompt": "Which option?",
            "options": [
                {"index": 1, "label": "A", "description": "choose A"},
                {"index": 2, "label": "B", "description": ""},
            ],
        },
        target="a3f2c1",
    )
    assert lines[0] == "pending question: Which option?"
    assert lines[1] == "  1. A — choose A"
    assert lines[2] == "  2. B"
    assert lines[3] == "answer with: klaude respond a3f2c1 --option N"


def test_pending_request_lines_free_text() -> None:
    lines = _pending_request_lines({"type": "question", "prompt": "Say what?", "options": []}, target="a3f2c1")
    assert lines[-1] == "answer with: klaude respond a3f2c1 --text '...'"


@pytest.mark.parametrize("json_mode", [False, True])
def test_brief_shows_request_and_recent_tools(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path, json_mode: bool
) -> None:
    from klaude_code.cli.main import app

    body = {
        "id": "session-id",
        "state": "idle",
        "work_dir": str(isolated_home),
        "last_user_message": "fix the tests",
        "current_tool_call": None,
        "recent_tool_calls": [
            {"call_id": "one", "activity": "Read: tests/example.py", "status": "success"},
            {"call_id": "two", "activity": "Bash: uv run pytest", "status": "error"},
        ],
        "last_assistant_message": "Found a failing test.",
        "file_change_summary": {
            "edited_files": [str(isolated_home / "src/example.py"), str(isolated_home / "src/example.py")],
            "created_files": [str(isolated_home / "tests/example.py")],
            "diff_lines_added": 5,
            "diff_lines_removed": 2,
        },
    }
    monkeypatch.setattr(process_client, "get_session_snapshot", lambda *_args, **_kwargs: body)

    result = CliRunner().invoke(app, ["brief", "session-id", *(["--json"] if json_mode else [])])

    assert result.exit_code == 0
    if json_mode:
        assert json.loads(result.output) == body
    else:
        assert "request: fix the tests" in result.output
        assert "recent tools:\n  [success] Read: tests/example.py\n  [error] Bash: uv run pytest" in result.output
        assert "current tool:" not in result.output
        assert "last message:\nFound a failing test." in result.output
        assert "files: +5/-2 (src/example.py, tests/example.py)" in result.output


@pytest.mark.parametrize("streaming", [False, True])
def test_brief_preserves_latest_text_and_both_ends_of_earlier_text(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path, streaming: bool
) -> None:
    from klaude_code.cli.main import app

    latest = "latest start " + "y" * 800 + " latest end"
    earlier = "earlier start " + "x" * 1000 + " earlier end"
    body = {
        "id": "session-id",
        "state": "working" if streaming else "idle",
        "work_dir": str(isolated_home),
        "recent_assistant_messages": [earlier, latest],
        "last_assistant_message": latest,
        "assistant_streaming": streaming,
    }
    monkeypatch.setattr(process_client, "get_session_snapshot", lambda *_args, **_kwargs: body)

    result = CliRunner().invoke(app, ["brief", "session-id", "--max-chars", "1400"])

    assert result.exit_code == 0
    assert len(result.output) <= 1400
    assert "earlier start" in result.output and "earlier end" in result.output
    assert "middle truncated" in result.output
    assert latest in result.output
    assert result.output.count(latest) == 1
    label = "last message (streaming):" if streaming else "last message:"
    assert label in result.output


@pytest.mark.parametrize("full_last", [False, True])
def test_brief_long_latest_text_preserves_tail_or_full_text(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path, full_last: bool
) -> None:
    from klaude_code.cli.main import app

    latest = "latest start " + "x" * 5000 + " latest end"
    body = {
        "id": "session-id",
        "state": "idle",
        "work_dir": str(isolated_home),
        "recent_assistant_messages": ["earlier", latest],
        "last_assistant_message": latest,
    }
    monkeypatch.setattr(process_client, "get_session_snapshot", lambda *_args, **_kwargs: body)

    args = ["brief", "session-id", "--max-chars", "500", *(["--full-last"] if full_last else [])]
    result = CliRunner().invoke(app, args)

    assert result.exit_code == 0
    assert "latest start" in result.output and "latest end" in result.output
    assert "earlier messages:" not in result.output
    if full_last:
        assert latest in result.output
    else:
        assert len(result.output) <= 500
        assert "middle truncated" in result.output


def test_watch_loop_supports_finite_refreshes() -> None:
    fetched = iter([[{"id": "one"}], [{"id": "two"}]])
    updates: list[list[dict[str, Any]]] = []
    sleeps: list[float] = []

    _watch_ps_rows(
        lambda: next(fetched),
        updates.append,
        interval=0.5,
        max_refreshes=2,
        sleep=sleeps.append,
    )

    assert updates == [[{"id": "one"}], [{"id": "two"}]]
    assert sleeps == [0.5]


def test_ps_table_rows_show_last_active_and_plain_activity() -> None:
    import time

    from klaude_code.cli.headless_cmd import _PS_COLUMNS, _ps_table_rows  # pyright: ignore[reportPrivateUsage]

    now = time.time()
    rows = [
        {"id": "a" * 32, "status": {"category": "idle"}, "updated_at": now - 300, "title": "t", "work_dir": "/w"},
        {"id": "b" * 32, "status": {"category": "working"}, "updated_at": now, "activity": "Bash: ls"},
    ]
    table = _ps_table_rows(rows)
    recent_index = _PS_COLUMNS.index("RECENT")
    assert table[0][recent_index] == "5m ago"
    assert table[1][recent_index] == "0s ago\nBash: ls"


def test_ps_watch_and_json_are_mutually_exclusive() -> None:
    from klaude_code.cli.main import app

    result = CliRunner().invoke(app, ["ps", "--watch", "--json"])

    assert result.exit_code == 2
    assert "--watch and --json are mutually exclusive" in result.output


@pytest.mark.parametrize(
    ("args", "raw", "display"),
    [
        (["ps"], "live:high@test", "live:high@test"),
        (["ps", "--watch"], "unique-id", "Legacy Model"),
        (["brief", "session-id"], "unique-id", "Legacy Model"),
        (["brief", "session-id"], "shared-id", "shared-id"),
    ],
)
def test_headless_model_labels_are_display_only(
    monkeypatch: pytest.MonkeyPatch, args: list[str], raw: str, display: str
) -> None:
    from klaude_code.cli.main import app

    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="test",
                provider_label="T",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[
                    ModelConfig(
                        model_name="live",
                        model_id="shared-id",
                        model_alias=["shared-id"],
                        model_label="Live",
                        supported_efforts=["high"],
                    ),
                    ModelConfig(model_name="legacy", model_id="unique-id", model_label="Legacy Model"),
                ],
            ),
            ProviderConfig(
                provider_name="other",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[ModelConfig(model_id="shared-id", model_label="Other Model")],
            ),
        ],
    )
    monkeypatch.setattr(config_loader, "load_config", lambda: config)
    body = {"id": "session-id", "state": "idle", "model": raw}
    monkeypatch.setattr(process_client, "list_sessions", lambda **_kwargs: [body])
    monkeypatch.setattr(process_client, "get_session_snapshot", lambda *_args, **_kwargs: body)

    def watch_once(fetch: Callable[[], list[dict[str, Any]]], update: Callable[[list[dict[str, Any]]], None]) -> None:
        _watch_ps_rows(fetch, update, max_refreshes=1)

    monkeypatch.setattr(headless_cmd, "_watch_ps_rows", watch_once)
    runner = CliRunner()
    result = runner.invoke(app, args, env={"COLUMNS": "120"})
    assert result.exit_code == 0, result.output
    assert display in result.output
    if raw != display:
        assert raw not in result.output

    machine = runner.invoke(app, [*[arg for arg in args if arg != "--watch"], "--json"])
    assert machine.exit_code == 0, machine.output
    assert json.loads(machine.output) == ({"sessions": [body]} if args[0] == "ps" else body)


@pytest.mark.parametrize(
    ("selector", "online", "expected"),
    [("shared", False, "First Model"), (None, False, "Second Model"), ("shared", True, "shared")],
)
def test_headless_model_label_uses_known_source(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, selector: str | None, online: bool, expected: str
) -> None:
    from klaude_code.cli.main import app

    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="first",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[
                    ModelConfig(model_name="shared", model_id="first-actual", model_label="First Model"),
                ],
            ),
            ProviderConfig(
                provider_name="second",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[
                    ModelConfig(model_name="second-model", model_id="shared", model_label="Second Model"),
                ],
            ),
        ],
    )
    monkeypatch.setattr(config_loader, "load_config", lambda: config)
    session = Session.create(work_dir=tmp_path)
    session.model_config_name = selector
    session.model_name = "first-actual" if selector else "shared"
    session.ensure_meta_exists()

    if online:

        async def online_sessions() -> dict[str, object]:
            return {session.id: object()}

        async def snapshot(*_args: Any, **kwargs: Any) -> dict[str, Any]:
            assert "include_model_source" not in kwargs
            return {"id": session.id, "state": "idle", "model": "shared"}

        monkeypatch.setattr(process_client, "_online", online_sessions)
        monkeypatch.setattr(process_client, "call_endpoint", snapshot)

    runner = CliRunner()
    for args in (["ps", "--history"], ["brief", session.id]):
        human = runner.invoke(app, args)
        assert human.exit_code == 0, human.output
        assert expected in human.output
        assert all(label not in human.output for label in {"First Model", "Second Model"} - {expected})

        machine = runner.invoke(app, [*args, "--json"])
        assert machine.exit_code == 0, machine.output
        payload = json.loads(machine.output)
        row = payload["sessions"][0] if args[0] == "ps" else payload
        assert row["model"] == "shared"
        assert row.get("model_config_name") == (selector if args[0] == "ps" else None)
        assert "_model_source" not in row


@pytest.mark.parametrize(
    "invalid_config",
    [b"provider_list:\n  - provider_name: test\n    model_list: [typo]\n", b"\xff", b"main_model: 2026-02-30\n"],
    ids=["invalid-model-entry", "non-utf8", "invalid-date"],
)
def test_invalid_config_keeps_saved_views_readable(
    monkeypatch: pytest.MonkeyPatch, isolated_home: Path, tmp_path: Path, invalid_config: bytes
) -> None:
    from klaude_code.cli.main import app

    config_path = isolated_home / ".klaude" / "klaude-config.yaml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_bytes(invalid_config)
    session = Session.create(work_dir=tmp_path)
    session.model_config_name = "saved-raw-model"
    session.ensure_meta_exists()
    stats = cost_cmd.ModelUsageStats(model_name="saved-raw-model", provider="test", input_tokens=100)
    day = cost_cmd.DailyStats(date="2026-01-01", by_model={(stats.model_name, stats.provider): stats})
    monkeypatch.setattr(cost_cmd, "aggregate_all_sessions", lambda: {day.date: day})

    runner = CliRunner()
    for args in (["ps", "--history"], ["brief", session.id], ["cost", "--all"]):
        result = runner.invoke(app, args)
        assert result.exit_code == 0, result.exception
        assert "saved-raw-model" in result.output


def test_ps_json_omits_null_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.cli.main import app

    monkeypatch.setattr(
        headless_cmd,
        "_fetch_rows",
        lambda *_args, **_kwargs: [{"id": "session-id", "name": None, "state": "idle", "activity": None}],
    )

    result = CliRunner().invoke(app, ["ps", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output) == {"sessions": [{"id": "session-id", "state": "idle"}]}


@pytest.mark.parametrize(
    "args, message",
    [
        (["output", "one", "two", "--follow"], "requires exactly one TARGET"),
        (["output", "one", "--follow", "--group", "batch"], "cannot be used with --group"),
        (["output", "one", "--follow", "--json"], "--follow and --json are mutually exclusive"),
        (["output", "one", "--follow", "--turns", "2"], "cannot be used with --turns or --transcript"),
        (["output", "one", "--follow", "--transcript"], "cannot be used with --turns or --transcript"),
    ],
)
def test_output_follow_rejects_incompatible_options(args: list[str], message: str) -> None:
    from klaude_code.cli.main import app

    result = CliRunner().invoke(app, args)

    assert result.exit_code == 2
    assert message in result.output


def test_output_follow_idle_returns_without_connecting(monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.cli.main import app

    monkeypatch.setattr(
        headless_cmd,
        "_fetch_output",
        lambda *_args, **_kwargs: {"id": "session-id", "state": "idle", "pending": False, "output": "old"},
    )

    async def fail_if_connected(*_args: object, **_kwargs: object) -> int:
        raise AssertionError("idle follow must not connect")

    monkeypatch.setattr(headless_cmd, "_follow_output_stream", fail_if_connected)

    result = CliRunner().invoke(app, ["output", "session-id", "--follow"])

    assert result.exit_code == 0
    assert result.output == ""


def test_follow_stream_prints_each_delta_once_and_exits_on_finish(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    snapshots = iter(
        [
            {"state": "working", "streaming_output": "hello "},
            {"state": "working", "streaming_output": "hello "},
            {"state": "working", "streaming_output": "hello world"},
            {"state": "idle", "output": "hello world"},
        ]
    )
    monkeypatch.setattr(headless_cmd, "_fetch_output", lambda *_a, **_k: next(snapshots))
    monkeypatch.setattr(headless_cmd, "FOLLOW_STATE_POLL_INTERVAL_SECONDS", 0)

    exit_code = asyncio.run(headless_cmd._follow_output_stream("session-id", initial_output=""))  # pyright: ignore[reportPrivateUsage]

    assert exit_code == 0
    assert capsys.readouterr().out == "hello world\n"


def test_follow_stream_reads_final_output_when_process_already_exited(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        headless_cmd,
        "_fetch_output",
        lambda *_args, **_kwargs: {
            "id": "session-id",
            "state": "idle",
            "pending": False,
            "output": "completed before polling",
        },
    )

    exit_code = asyncio.run(headless_cmd._follow_output_stream("session-id", initial_output="old output"))  # pyright: ignore[reportPrivateUsage]

    assert exit_code == 0
    assert capsys.readouterr().out == "completed before polling\n"


def test_headless_help_lists_watch_follow_and_no_approval_options() -> None:
    from klaude_code.cli.main import app

    runner = CliRunner()
    ps_help = runner.invoke(app, ["ps", "--help"])
    output_help = runner.invoke(app, ["output", "--help"])
    run_help = runner.invoke(app, ["run", "--help"])
    respond_help = runner.invoke(app, ["respond", "--help"])

    assert ps_help.exit_code == 0
    assert "--watch" in ps_help.output
    assert output_help.exit_code == 0
    assert "--follow" in output_help.output
    assert run_help.exit_code == 0
    assert "--approval" not in run_help.output
    assert respond_help.exit_code == 0
    assert "--approve" not in respond_help.output


def test_order_rows_as_tree_places_children_under_parent() -> None:
    from klaude_code.cli.headless_cmd import _order_rows_as_tree  # pyright: ignore[reportPrivateUsage]

    rows = [
        {"id": "p1"},
        {"id": "p2"},
        {"id": "c1", "parent_session_id": "p1"},
        {"id": "c2", "parent_session_id": "p2"},
        {"id": "orphan", "parent_session_id": "missing"},
    ]
    ordered = [row["id"] for row in _order_rows_as_tree(rows)]
    assert ordered == ["p1", "c1", "p2", "c2", "orphan"]


@pytest.mark.parametrize("command,action", [("unpause", "resume"), ("dismiss", "dismiss")])
def test_session_control_is_explicit(monkeypatch: pytest.MonkeyPatch, command: str, action: str) -> None:
    from klaude_code.cli.main import app

    calls: list[tuple[str, str]] = []
    body = {"session_id": "session-id", "state": "idle", "status": {"category": "idle"}}

    def control(target: str, *, action: str) -> dict[str, Any]:
        calls.append((target, action))
        return body

    monkeypatch.setattr(process_client, "control_session", control)

    result = CliRunner().invoke(app, [command, "session-id", "--json"])

    assert result.exit_code == 0
    assert json.loads(result.output) == body
    assert calls == [("session-id", action)]
