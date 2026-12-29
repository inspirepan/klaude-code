"""Compare real Blood inspector reports and Notice layouts with the Python TUI."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

from wcwidth import wcswidth

ROOT = Path(__file__).resolve().parents[3]
WIDTHS = (40, 80, 120)
SYMBOLS = {
    "system_prompt": "◆",
    "system_tools": "■",
    "memory": "●",
    "skills": "▲",
    "messages": "█",
    "autocompact_reserve": "▒",
}
MODEL = "模型-" + "开发👩‍💻é" * 8 + "-v1"
MEMORY = "/中文项目/" + "长路径📁/" * 9 + "AGENTS.md"
type Row = dict[str, Any]


def build(stage: Path) -> Path:
    binary = stage / "inspector"
    subprocess.run(
        [
            ROOT / "scripts/blood-module",
            "--driver",
            Path(__file__).with_name("driver.blood"),
            binary,
            "tui",
            "context",
            "config",
            "session",
        ],
        check=True,
        timeout=180,
    )
    return binary


def cases() -> list[Row]:
    meta = {"id": "session-" + "ab12" * 12, "work_dir": "/用户/" + "示例 项目/" * 8}
    user = {"type": "UserMessage", "data": {"parts": [{"type": "text", "text": "检查一下 test"}]}}
    assistant = {"type": "AssistantMessage", "data": {"parts": [], "usage": {"input_tokens": 8, "output_tokens": 10}}}
    model = {
        "model_name": "internal-name",
        "model_label": MODEL,
        "model_id": "test/" + "long-model-path-" * 5,
        "system": "You are a test assistant. " * 150,
        "tools": [
            {"name": "WebFetch", "description": "Get a page.", "parameters": {"type": "object"}},
            {"name": "ListPeers", "description": "List peers.", "parameters": {}},
        ],
        "pending_attachments": [
            {
                "role": "developer",
                "parts": [{"type": "text", "text": f"Contents of {MEMORY} (project)\n" + "规则" * 30}],
                "ui_extra": {"items": [{"type": "memory_loaded", "files": [{"path": MEMORY}]}]},
            },
            {
                "role": "developer",
                "parts": [{"type": "text", "text": "技能说明" * 90}],
                "ui_extra": {"items": [{"type": "skill_listing", "names": ["中文技能", "review"]}]},
            },
        ],
        "context_limit": 16000,
        "max_tokens": 2048,
        "api_key": "fixture-secret-must-not-appear",
    }
    main = {
        "model_name": "hidden",
        "model_label": MODEL,
        "provider": "openrouter/Amazon Bedrock",
        "provider_label": "OpenRouter",
        "task_duration_s": 1795,
        "turn_count": 49,
        "usage": {
            "input_tokens": 30000,
            "cached_tokens": 20000,
            "cache_write_tokens": 5000,
            "output_tokens": 2000,
            "reasoning_tokens": 500,
            "input_cost": 1,
            "context_size": 1000,
            "context_limit": 10000,
            "max_tokens": 1000,
            "throughput_tps": 23.9,
        },
    }
    child = {"model_name": "shared-model", "sub_agent_name": "finder"}
    children = [
        {**child, "description": "scan UI", "usage": {"input_cost": 1, "currency": "CNY"}},
        {**child, "description": "scan tools", "usage": {"output_cost": 2, "currency": "CNY"}},
        {**child, "description": "scan repo", "usage": {"input_cost": 0, "input_tokens": 1}},
    ]
    events = [
        user,
        {"type": "AssistantMessage", "data": {"parts": [{"type": "tool_call", "tool_name": "Read", "call_id": "c"}]}},
        {"type": "ToolResultMessage", "data": {"call_id": "c", "status": "success", "output_text": "ok"}},
        {"type": "TaskMetadataItem", "data": {"main_agent": main, "sub_agent_task_metadata": children}},
        {"type": "TaskMetadataItem", "data": {"background_task_id": "lost"}},
        {"type": "LLMRequestEntry", "data": {"kind": "cache_warm", "usage": {"cache_read_cost": 0.03}}},
    ]
    warming = {"mode": "always", "state": "scheduled", "next_warm_in_s": 269.8, "expected_savings": 0.075}
    return [
        {"meta": meta, "events": [], "model": {"model_name": "Empty"}},
        {"meta": {**meta, "cache_warming": warming}, "events": events, "model": model},
        {"meta": meta, "events": [user], "model": {**model, "context_limit": 0}},
        {"meta": meta, "events": [user, assistant], "model": {"model_id": "Calibrated", "context_limit": 12}},
    ]


def compare(row: Row) -> None:
    from rich.console import Console

    from klaude_code.protocol import events
    from klaude_code.protocol.models import ContextUsageUIExtra, SessionStatsUIExtra
    from klaude_code.tui.components.command_output import render_session_stats
    from klaude_code.tui.components.common import format_number
    from klaude_code.tui.components.context_usage import _allocate_cells, render_context_usage
    from klaude_code.tui.components.rich.theme import get_theme

    stats = SessionStatsUIExtra.model_validate(row["stats"])
    usage = ContextUsageUIExtra.model_validate(row["usage"])
    console = Console(width=240, theme=get_theme().app_theme, no_color=True)
    with console.capture() as capture:
        console.print(render_session_stats(events.SessionStatsEvent(session_id=stats.session_id, stats=stats)))
        console.print(render_context_usage(events.ContextUsageEvent(session_id=stats.session_id, usage=usage)))
    reference = " ".join(capture.get().split())
    total = reference.split("Total cost ", 1)[1].split(" Settled usage", 1)[0]
    cells = Counter(SYMBOLS[key] for key in _allocate_cells(usage))
    cells["·"] = 200 - cells.total()
    for width in WIDTHS:
        view = row["views"][str(width)]
        status, context = view["status"], view["context"]
        for text in (status, context):
            assert "\x1b" not in text and "…" not in text
            for line in text.splitlines():
                assert 0 <= wcswidth(line) <= width, (width, line)
        flat = " ".join(status.split())
        assert "Session status Total cost " + total in flat
        assert stats.events_file_path.replace(" ", "") in "".join(status.split())
        if stats.main_agent_by_model:
            for metric in (
                "Main agent · USD 1.0000",
                "Sub-agents · 4 runs",
                "CNY 3.0000",
                "1 unknown",
                "in 5k",
                "cache 20k",
                "cache write 5k",
                "out 1.5k",
                "thought 500",
                "ctx 1k/9k (11.1%)",
                "29m55s",
                "23.9 tok/s",
                "49 steps",
                "in 4m 30s",
                "est. savings $0.075",
                "Usage unavailable",
            ):
                assert metric in reference and metric in flat, (width, metric, flat)
            assert status.count("finder") == 3 and flat.index("scan tools") < flat.index("scan UI") < flat.index(
                "scan repo"
            )
        assert context.startswith("  Context Usage") and "internal-name" not in context
        compact = "".join(context.split())
        assert (usage.model_label or usage.model_name) in compact and usage.model_id in compact
        summary = format_number(usage.used_tokens)
        if usage.context_limit:
            summary += f"/{format_number(usage.context_limit)} tokens ({usage.usage_percent:.1f}%)"
        else:
            summary += " tokens"
            assert "%" not in context
        assert summary in reference and summary in context
        assert ("Estimated locally" in context) == ("Estimated locally" in reference) == (not usage.is_calibrated)
        for category in usage.categories:
            line = next(line for line in context.splitlines() if category.label in line)
            assert format_number(category.tokens) in line
            if usage.context_limit:
                assert f"{category.tokens / usage.context_limit:.1%}" in line
        for section in usage.details:
            for entry in section.entries:
                assert entry.name + format_number(entry.tokens) in compact
        if width >= 80:
            grid = context.split("\n  \n", 1)[1].splitlines()[:8]
            actual = "".join(line[2:].split("   ", 1)[0].replace(" ", "") for line in grid)
            assert Counter(actual) == cells, (width, actual, cells)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="klaude-inspector-") as tmp:
        stage = Path(tmp)
        binary = build(stage)
        env = {"PATH": os.environ["PATH"], "HOME": tmp}
        os.environ.clear()
        os.environ.update(env)
        inputs = [dict(case, widths=WIDTHS) for case in cases()]
        result = subprocess.run(
            [binary],
            input=json.dumps(inputs, ensure_ascii=False),
            text=True,
            capture_output=True,
            cwd=stage,
            env=env,
            timeout=30,
            check=True,
        )
        assert "fixture-secret-must-not-appear" not in result.stdout + result.stderr
        rows = [json.loads(line) for line in result.stdout.splitlines()]
        assert len(rows) == len(inputs)
        for row in rows:
            compare(row)
        print(f"Inspector comparison passed for {len(rows)} sessions × {len(WIDTHS)} widths × 2 notices")


if __name__ == "__main__":
    main()
