from __future__ import annotations

import asyncio
import json

import pytest
from rich.text import Text

from klaude_code.protocol import events, tools
from klaude_code.protocol.background_task import (
    BackgroundTaskSnapshot,
    TaskReference,
    TaskResponse,
    format_task_response,
)
from klaude_code.protocol.models import ShellTaskUIExtra, SubAgentState
from klaude_code.protocol.models.tool_ui import ControlUIExtra
from klaude_code.protocol.shell_task import ShellTaskSnapshot
from klaude_code.tui.display import TUIDisplay
from klaude_code.tui.transcript_detail import Detail

from .test_transcript_rebuild import _welcome
from .test_transcript_toggle import make_envelope, patch_scrollback_writes


def _plain(text: str) -> str:
    return Text.from_ansi(text).plain


def test_parallel_tools_out_of_order_never_interleave_and_keep_rail_binding(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def run() -> None:
        writes = patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        display._detail.set(Detail.FULL)
        try:
            await display.consume_envelope(make_envelope(_welcome("main")))
            await display.consume_envelope(make_envelope(events.TaskStartEvent(session_id="main", model_id="m")))
            capsys.readouterr()

            # Launch 3 concurrent calls; none should leak into scrollback before its result arrives.
            for call_id, path in (("c1", "alpha.py"), ("c2", "beta.py"), ("c3", "gamma.py")):
                await display.consume_envelope(
                    make_envelope(
                        events.ToolCallEvent(
                            session_id="main",
                            tool_call_id=call_id,
                            tool_name=tools.READ,
                            arguments=json.dumps({"file_path": path}),
                        )
                    )
                )
            assert capsys.readouterr().out == ""

            # Complete out of order: c2 -> c3 -> c1.
            for call_id, body in (
                ("c2", "1→BETA_BODY"),
                ("c3", "1→GAMMA_BODY"),
                ("c1", "1→ALPHA_BODY"),
            ):
                await display.consume_envelope(
                    make_envelope(
                        events.ToolResultEvent(
                            session_id="main",
                            tool_call_id=call_id,
                            tool_name=tools.READ,
                            result=body,
                            status="success",
                        )
                    )
                )

            live = _plain(capsys.readouterr().out)
            await display.consume_envelope(make_envelope(events.RefreshDisplayEvent(session_id="main")))
            rebuilt = _plain(writes[-1][0])

            for label, output in (("live", live), ("rebuilt", rebuilt)):
                lines = [line.rstrip() for line in output.splitlines()]
                idx_beta = next(i for i, line in enumerate(lines) if "beta.py" in line)
                idx_gamma = next(i for i, line in enumerate(lines) if "gamma.py" in line)
                idx_alpha = next(i for i, line in enumerate(lines) if "alpha.py" in line)
                assert idx_beta < idx_gamma < idx_alpha, f"{label} wrong completion order:\n{output}"
                # Each call header is immediately followed by its own rail-bound body, separated by a blank line.
                assert "│" in lines[idx_beta + 1] and "BETA_BODY" in lines[idx_beta + 1]
                assert lines[idx_beta + 2] == ""
                assert "│" in lines[idx_gamma + 1] and "GAMMA_BODY" in lines[idx_gamma + 1]
                assert lines[idx_gamma + 2] == ""
                assert "│" in lines[idx_alpha + 1] and "ALPHA_BODY" in lines[idx_alpha + 1]
        finally:
            await display.stop()

    asyncio.run(run())


def test_concurrent_sub_agents_isolate_atomic_blocks_and_show_switch_headers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def run() -> None:
        patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        display._detail.set(Detail.FULL)
        try:
            await display.consume_envelope(make_envelope(_welcome("main")))
            await display.consume_envelope(make_envelope(events.TaskStartEvent(session_id="main", model_id="m")))
            await display.consume_envelope(
                make_envelope(
                    events.TaskStartEvent(
                        session_id="child-a",
                        parent_session_id="main",
                        sub_agent_state=SubAgentState(
                            sub_agent_type="finder", sub_agent_desc="Audit cache", sub_agent_prompt="check cache"
                        ),
                    )
                )
            )
            await display.consume_envelope(
                make_envelope(
                    events.TaskStartEvent(
                        session_id="child-b",
                        parent_session_id="main",
                        sub_agent_state=SubAgentState(
                            sub_agent_type="reviewer", sub_agent_desc="Review WS", sub_agent_prompt="check ws"
                        ),
                    )
                )
            )
            capsys.readouterr()

            # Both children issue concurrent calls; results interleave across sessions.
            for sid, cid, cmd in (
                ("child-a", "a1", "echo A1"),
                ("child-b", "b1", "echo B1"),
                ("child-a", "a2", "echo A2"),
            ):
                await display.consume_envelope(
                    make_envelope(
                        events.ToolCallEvent(
                            session_id=sid,
                            tool_call_id=cid,
                            tool_name=tools.BASH,
                            arguments=json.dumps({"command": cmd}),
                        )
                    )
                )

            for sid, cid, out in (
                ("child-a", "a1", "OUT_A1"),
                ("child-b", "b1", "OUT_B1"),
                ("child-a", "a2", "OUT_A2"),
            ):
                await display.consume_envelope(
                    make_envelope(
                        events.ToolResultEvent(
                            session_id=sid,
                            tool_call_id=cid,
                            tool_name=tools.BASH,
                            result=out,
                            status="success",
                        )
                    )
                )

            plain = _plain(capsys.readouterr().out)
            lines = [line.rstrip() for line in plain.splitlines()]

            # Every call stays directly paired with its own rail output inside its child gutter.
            for cmd, out in (("echo A1", "OUT_A1"), ("echo B1", "OUT_B1"), ("echo A2", "OUT_A2")):
                cmd_idx = next(i for i, line in enumerate(lines) if cmd in line)
                assert lines[cmd_idx].startswith("▌ ")
                assert lines[cmd_idx + 1].startswith("▌ ") and "│" in lines[cmd_idx + 1] and out in lines[cmd_idx + 1]

            # Switching from child-b back to child-a prints a top-level blank separator and child-a switch header.
            b1_out_idx = next(i for i, line in enumerate(lines) if "OUT_B1" in line)
            a2_cmd_idx = next(i for i, line in enumerate(lines) if "echo A2" in line)
            between = lines[b1_out_idx + 1 : a2_cmd_idx]
            assert "" in between
            assert any("Finder  Audit cache" in line for line in between)
        finally:
            await display.stop()

    asyncio.run(run())


def test_expanded_background_shell_and_tasks_deduplicate_ids_headers_and_callbacks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def run() -> None:
        patch_scrollback_writes(monkeypatch)
        display = TUIDisplay()
        display._detail.set(Detail.FULL)
        task_id = "b01fb75ab8ba4678949642cbe60e543b"
        running_shell = ShellTaskSnapshot(
            task_id=task_id,
            session_id="main",
            command="jj bookmark list",
            description="清理并验证二十个本地书签",
            work_dir="/tmp",
            status="running",
            background=True,
            started_at=10.0,
            output_path="/tmp/shell_tasks/b01fb75ab8ba4678949642cbe60e543b.log",
        )
        done_shell = running_shell.model_copy(update={"status": "completed", "exit_code": 0, "ended_at": 12.0})
        done_bg = BackgroundTaskSnapshot(
            ref=TaskReference(kind="shell", owner_session_id="main", task_id=task_id, run_id="r1"),
            status="completed",
            description="清理并验证二十个本地书签",
            started_at=10.0,
            ended_at=12.0,
            shell=done_shell,
            delivery_id=f"task-result:{task_id}",
        )
        tasks_response = TaskResponse(tasks=[done_bg], output="Forgot 20 local bookmarks.\nmain\n")

        try:
            await display.consume_envelope(make_envelope(_welcome("main")))
            await display.consume_envelope(make_envelope(events.TaskStartEvent(session_id="main", model_id="m")))
            await display.consume_envelope(
                make_envelope(events.ShellTasksUpdatedEvent(session_id="main", tasks=[running_shell]))
            )
            await display.consume_envelope(
                make_envelope(events.BackgroundTasksUpdatedEvent(session_id="main", tasks=[done_bg]))
            )
            capsys.readouterr()

            # 1) ManageShell(wait) returning still-running collapses to one single line.
            await display.consume_envelope(
                make_envelope(
                    events.ToolCallEvent(
                        session_id="main",
                        tool_call_id="shell-wait",
                        tool_name=tools.MANAGE_SHELL,
                        arguments=json.dumps({"action": "wait", "task_id": task_id}),
                    )
                )
            )
            await display.consume_envelope(
                make_envelope(
                    events.ToolResultEvent(
                        session_id="main",
                        tool_call_id="shell-wait",
                        tool_name=tools.MANAGE_SHELL,
                        result="running",
                        status="success",
                        ui_extra=ShellTaskUIExtra(action="wait", tasks=[running_shell]),
                    )
                )
            )

            # 2) ManageTasks(wait) returning completed merges status into header and shows rail-bound output once.
            await display.consume_envelope(
                make_envelope(
                    events.ToolCallEvent(
                        session_id="main",
                        tool_call_id="tasks-wait",
                        tool_name=tools.MANAGE_TASKS,
                        arguments=json.dumps({"action": "wait", "task_id": task_id}),
                    )
                )
            )
            await display.consume_envelope(
                make_envelope(
                    events.ToolResultEvent(
                        session_id="main",
                        tool_call_id="tasks-wait",
                        tool_name=tools.MANAGE_TASKS,
                        result=format_task_response(tasks_response),
                        status="success",
                        ui_extra=ControlUIExtra(data=tasks_response.model_dump(mode="json")),
                    )
                )
            )

            # 3) Automatic task_completion callback for the same finished task is deduplicated.
            await display.consume_envelope(
                make_envelope(
                    events.UserMessageEvent(
                        session_id="main",
                        source="task_completion",
                        content="",
                        task_response=tasks_response,
                    )
                )
            )

            out = _plain(capsys.readouterr().out)
            lines = [line.rstrip() for line in out.splitlines()]

            # Short 8-char ID used instead of noisy 32-char UUID in headers.
            assert "b01fb75a" in out
            assert f"id: {task_id}" not in out
            # ManageShell(wait) running collapsed to a single line followed by a blank line.
            shell_idx = next(i for i, line in enumerate(lines) if "$ Shell" in line)
            assert "清理并验证二十个本地书签 · b01fb75a · running" in lines[shell_idx]
            assert lines[shell_idx + 1] == ""
            # ManageTasks(wait) header includes status; description is NOT repeated in the body.
            tasks_idx = next(i for i, line in enumerate(lines) if "Tasks" in line)
            header_text = " ".join(line.strip() for line in lines[tasks_idx : tasks_idx + 2] if "│" not in line)
            assert "清理并验证二十个本地书签 · b01fb75a · Bash · completed · exit 0" in header_text
            assert out.count("清理并验证二十个本地书签") == 2
            assert any("│" in line and "Forgot 20 local bookmarks." in line for line in lines[tasks_idx + 1 :])
            # Duplicate automatic callback was suppressed.
            assert "› Task" not in out
        finally:
            await display.stop()

    asyncio.run(run())


def test_task_response_truncated_output_uses_tool_result_gray_style() -> None:
    from rich.console import Console

    from klaude_code.tui.components.background_tasks import render_task_response
    from klaude_code.tui.components.rich.theme import ThemeKey, get_theme

    response = TaskResponse(
        tasks=[
            BackgroundTaskSnapshot(
                ref=TaskReference(kind="shell", owner_session_id="main", task_id="03ea3ca51234", run_id="r1"),
                status="completed",
                description="检查流水线",
                started_at=1.0,
                ended_at=3.0,
                delivery_id="task-result:03ea3ca51234",
            )
        ],
        output='{"name":"test:media","status":"manual"}\n{"name":"check-and-build","status":"success"}\n',
    )
    rendered = render_task_response(
        response,
        detail=Detail.FULL,
        max_lines=10,
        skip_single_task_header=True,
    )
    assert rendered is not None
    theme = get_theme("light").app_theme
    console = Console(width=100, color_system="truecolor", theme=theme)
    segments = [seg for line in console.render_lines(rendered) for seg in line]
    body_segments = [seg for seg in segments if "test:media" in seg.text]
    assert body_segments
    expected_color = console.get_style(ThemeKey.TOOL_RESULT).color
    assert all(seg.style is not None and seg.style.color == expected_color for seg in body_segments)
