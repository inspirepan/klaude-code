from __future__ import annotations

import asyncio
import datetime
import json
from base64 import b64encode
from io import BytesIO
from pathlib import Path

from PIL import Image

from klaude_code.agent.attachments import memory
from klaude_code.agent.attachments.env_delta import env_delta_attachment
from klaude_code.agent.context_hygiene import ContextHygieneState, apply_context_hygiene
from klaude_code.agent.system_prompt import load_system_prompt
from klaude_code.llm.input_common import DeveloperAttachment, apply_inline_image_budget
from klaude_code.protocol import message, tools
from klaude_code.session import Session


def _sample_data_url(size: int) -> str:
    buf = BytesIO()
    with Image.new("RGB", (size, size), color=(10, 20, 30)) as img:
        img.save(buf, format="PNG", compress_level=0)
    return f"data:image/png;base64,{b64encode(buf.getvalue()).decode('ascii')}"


def test_dual_threshold_hysteresis_image_eviction() -> None:
    url = _sample_data_url(16)
    unit = len(url)
    # 4 images = 4*unit; trigger = 3.5*unit, target = 2.1*unit -> should trim down to 2 most recent images
    attached: list[tuple[message.Message, DeveloperAttachment]] = [
        (
            message.UserMessage(parts=[message.ImageURLPart(url=url, frozen=True)]),
            DeveloperAttachment(),
        )
        for _ in range(4)
    ]
    trimmed = apply_inline_image_budget(
        attached,
        max_dimension=4000,
        inline_payload_budget_bytes=int(unit * 3.5),
        inline_payload_target_bytes=int(unit * 2.1),
    )
    kept_flags = [
        isinstance(msg, message.UserMessage) and any(isinstance(p, message.ImageURLPart) for p in msg.parts)
        for msg, _ in trimmed
    ]
    assert kept_flags == [False, False, True, True]

    # Appending a 5th image keeps total at 3*unit <= 3.5*unit: MUST NOT evict the 3rd image (true hysteresis).
    attached_5 = [
        *attached,
        (
            message.UserMessage(parts=[message.ImageURLPart(url=url, frozen=True)]),
            DeveloperAttachment(),
        ),
    ]
    trimmed_5 = apply_inline_image_budget(
        attached_5,
        max_dimension=4000,
        inline_payload_budget_bytes=int(unit * 3.5),
        inline_payload_target_bytes=int(unit * 2.1),
    )
    kept_flags_5 = [
        isinstance(msg, message.UserMessage) and any(isinstance(p, message.ImageURLPart) for p in msg.parts)
        for msg, _ in trimmed_5
    ]
    assert kept_flags_5 == [False, False, True, True, True]


def test_monorepo_intermediate_ancestors_override_and_worktree_dedup(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "AGENTS.md").write_text("root rules\n", encoding="utf-8")
    pkg = repo / "packages" / "core" / "sub"
    pkg.mkdir(parents=True)
    (repo / "packages" / "AGENTS.md").write_text("packages rules\n", encoding="utf-8")
    (repo / "packages" / "core" / "AGENTS.override.md").write_text("override rules\n", encoding="utf-8")
    (repo / "packages" / "core" / "AGENTS.md").write_text("base rules\n", encoding="utf-8")

    dirs = memory.get_project_memory_dirs(work_dir=pkg)
    assert repo / "packages" in dirs
    assert repo / "packages" / "core" in dirs
    assert repo in dirs
    assert memory._get_memory_path(repo / "packages" / "core") == repo / "packages" / "core" / "AGENTS.override.md"

    # Linked worktree nested inside main repo should skip shadowed main repo root
    (repo / ".git" / "worktrees" / "wt1").mkdir(parents=True)
    wt = repo / ".worktrees" / "wt1"
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {repo / '.git' / 'worktrees' / 'wt1'}\n", encoding="utf-8")
    (wt / "AGENTS.md").write_text("wt rules\n", encoding="utf-8")
    wt_dirs = memory.get_project_memory_dirs(work_dir=wt)
    assert wt in wt_dirs
    assert repo not in wt_dirs


def test_lazy_memory_diff_hot_reload(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    work = tmp_path / "proj"
    work.mkdir()
    agents_file = work / "AGENTS.md"
    agents_file.write_text("# Rules\n" + "\n".join(f"- rule {i}" for i in range(40)) + "\n", encoding="utf-8")

    session = Session(work_dir=work)
    first = asyncio.run(memory.memory_attachment(session))
    assert first is not None
    assert "rule 0" in message.join_text_parts(first.parts)

    # Unchanged: second call produces nothing
    second = asyncio.run(memory.memory_attachment(session))
    assert second is None

    # Modify one line on disk: lazy diff reload should emit a compact unified diff
    agents_file.write_text(
        "# Rules\n" + "\n".join(f"- rule {i}" for i in range(40)) + "\n- new rule 40\n",
        encoding="utf-8",
    )
    third = asyncio.run(memory.memory_attachment(session))
    assert third is not None
    text = message.join_text_parts(third.parts)
    assert "(diff):" in text
    assert "+- new rule 40" in text

    # Subsequent call with no new edits produces nothing
    assert asyncio.run(memory.memory_attachment(session)) is None


def test_frozen_baseline_date_and_env_delta_attachment(tmp_path: Path) -> None:
    prompt = load_system_prompt("gpt-5.4", work_dir=tmp_path, baseline_date="2026-01-01")
    assert "Today's Date: 2026-01-01" in prompt

    session = Session(work_dir=tmp_path)
    # Same day -> no delta
    assert asyncio.run(env_delta_attachment(session)) is None

    # Session created yesterday -> emits date delta once
    session.created_at = (datetime.datetime.now() - datetime.timedelta(days=1)).timestamp()
    delta = asyncio.run(env_delta_attachment(session))
    assert delta is not None
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    assert f"Current date is now {today}." in message.join_text_parts(delta.parts)

    session.conversation_history.append(delta)
    # Already announced -> no duplicate delta
    assert asyncio.run(env_delta_attachment(session)) is None


def test_context_hygiene_persists_context_edit_entry_across_resume(tmp_path: Path) -> None:
    session = Session(work_dir=tmp_path)
    target = str(tmp_path / "big.txt")
    big_content = "A" * 45_000
    call1 = message.ToolCallPart(
        call_id="w1",
        tool_name=tools.WRITE,
        arguments_json=json.dumps({"file_path": target, "content": big_content}),
    )
    call2 = message.ToolCallPart(
        call_id="w2",
        tool_name=tools.WRITE,
        arguments_json=json.dumps({"file_path": target, "content": "replaced"}),
    )
    session.conversation_history.extend(
        [
            message.UserMessage(parts=[message.TextPart(text="write")]),
            message.AssistantMessage(parts=[call1]),
            message.ToolResultMessage(call_id="w1", tool_name=tools.WRITE, status="success", output_text="ok"),
            message.AssistantMessage(parts=[call2]),
            message.ToolResultMessage(call_id="w2", tool_name=tools.WRITE, status="success", output_text="ok"),
        ]
    )

    state1 = ContextHygieneState()
    projected1 = apply_context_hygiene(session, state=state1)
    assert any(isinstance(item, message.ContextEditEntry) for item in session.conversation_history)
    first_assistant_1 = next(item for item in projected1 if isinstance(item, message.AssistantMessage))
    first_call_1 = next(part for part in first_assistant_1.parts if isinstance(part, message.ToolCallPart))
    assert "Content omitted" in first_call_1.arguments_json

    # Simulate process restart with a brand-new ContextHygieneState on the same history
    state2 = ContextHygieneState()
    projected2 = apply_context_hygiene(session, state=state2)
    first_assistant_2 = next(item for item in projected2 if isinstance(item, message.AssistantMessage))
    first_call_2 = next(part for part in first_assistant_2.parts if isinstance(part, message.ToolCallPart))
    assert first_call_2.arguments_json == first_call_1.arguments_json
