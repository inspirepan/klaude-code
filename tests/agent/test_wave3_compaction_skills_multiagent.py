from __future__ import annotations

import asyncio
from pathlib import Path

from klaude_code.agent.attachments.skills import _format_skill_block_str, available_skills_attachment_for
from klaude_code.agent.compaction.compaction import (
    CompactionResult,
    SpeculativeCompactionSlot,
    _extract_preserved_user_messages,
    _format_preserved_user_messages,
    should_precompact_threshold,
)
from klaude_code.agent.llm_request import LLMRequestLog
from klaude_code.agent.runtime.task_manager import TaskManager
from klaude_code.agent.system_prompt import load_system_prompt
from klaude_code.protocol import message
from klaude_code.protocol.background_task import BackgroundTaskSnapshot, TaskReference, TaskRequest
from klaude_code.session import Session
from klaude_code.skill.loader import Skill, SkillLoader
from klaude_code.skill.prompt_templates import (
    discover_prompt_templates,
    expand_prompt_template,
    parse_command_args,
    substitute_template_args,
)


def test_preserved_user_messages_and_precompact_threshold() -> None:
    msgs: list[message.Message] = [
        message.UserMessage(parts=[message.TextPart(text="Keep responses in Chinese.")]),
        message.UserMessage(parts=[message.TextPart(text="task done")], source="task_completion"),
        message.UserMessage(parts=[message.TextPart(text="Never touch auth.py.")]),
    ]
    kept = _extract_preserved_user_messages(msgs)
    assert kept == ["Keep responses in Chinese.", "Never touch auth.py."]
    block = _format_preserved_user_messages(msgs)
    assert "<user-messages>" in block
    assert "Never touch auth.py." in block

    # For 100k context, 32k max_tokens -> effective=68k, reserve=17k -> threshold=51k, 85%=43350
    assert should_precompact_threshold(current_tokens=40_000, context_limit=100_000, max_tokens=32_000) is False
    assert should_precompact_threshold(current_tokens=45_000, context_limit=100_000, max_tokens=32_000) is True
    assert should_precompact_threshold(current_tokens=55_000, context_limit=100_000, max_tokens=32_000) is False


def test_speculative_compaction_slot_adopt_and_invalidate(tmp_path: Path) -> None:
    session = Session(work_dir=tmp_path)
    session.conversation_history.extend(
        [
            message.UserMessage(parts=[message.TextPart(text="u1")]),
            message.AssistantMessage(parts=[message.TextPart(text="a1")]),
        ]
    )

    slot = SpeculativeCompactionSlot()

    async def _run() -> None:
        done_result = CompactionResult(
            summary="## Goal\nok",
            first_kept_index=1,
            tokens_before=50_000,
            details=None,
            kept_items_brief=[],
        )

        done_log = LLMRequestLog()

        async def _done() -> tuple[CompactionResult, LLMRequestLog]:
            return done_result, done_log

        task = asyncio.create_task(_done())
        await task
        slot._task = task
        slot._model_name = "gpt-5.4"
        slot._started_history_len = len(session.conversation_history)
        slot._prefix_tail_id = id(session.conversation_history[-1])
        slot._latest_compaction_id = None

        # Appending new turn after precompact started keeps prefix valid -> adopt!
        session.conversation_history.append(message.UserMessage(parts=[message.TextPart(text="u2")]))
        adopted = slot.take_if_ready(session=session, model_name="gpt-5.4")
        assert adopted is not None
        assert adopted[0] is done_result
        assert adopted[1] is done_log
        assert slot.take_if_ready(session=session, model_name="gpt-5.4") is None

        # New CompactionEntry (e.g. handoff) invalidates precomputed summary even if prefix tail matches!
        task2 = asyncio.create_task(_done())
        await task2
        slot._task = task2
        slot._model_name = "gpt-5.4"
        slot._started_history_len = len(session.conversation_history)
        slot._prefix_tail_id = id(session.conversation_history[-1])
        slot._latest_compaction_id = None
        session.conversation_history.append(message.CompactionEntry(summary="handoff", first_kept_index=2))
        assert slot.take_if_ready(session=session, model_name="gpt-5.4") is None

    asyncio.run(_run())


def test_skill_disable_model_invocation_dirty_yaml_budget_and_companions(tmp_path: Path) -> None:
    # Dirty YAML unquoted colon + inline comment on boolean flag + companion files
    hidden_dir = tmp_path / "hidden-skill"
    hidden_dir.mkdir()
    (hidden_dir / "SKILL.md").write_text(
        "---\nname: hidden-skill\ndescription: Deploy: production release helper\ndisable-model-invocation: true # scope: manual\n---\nbody\n",
        encoding="utf-8",
    )
    (hidden_dir / "scripts").mkdir()
    (hidden_dir / "scripts" / "deploy.sh").write_text("echo ok\n", encoding="utf-8")

    loader = SkillLoader()
    loaded = loader.load_skill(hidden_dir / "SKILL.md", location="project")
    assert loaded is not None
    assert loaded.description == "Deploy: production release helper"
    assert loaded.disable_model_invocation is True

    loader.loaded_skills = {loaded.name: loaded}
    # Excluded from model-visible XML catalog AND incremental available_skills announcements
    assert "hidden-skill" not in loader.get_skills_xml()
    session = Session(work_dir=tmp_path)
    visible_skill = Skill(
        name="visible-skill",
        description="Visible",
        location="project",
        skill_path=tmp_path / "visible-skill" / "SKILL.md",
        base_dir=tmp_path / "visible-skill",
    )
    first_msg = asyncio.run(
        available_skills_attachment_for(session, get_available_skills_for_session_fn=lambda _s: [visible_skill])
    )
    assert first_msg is not None
    # Adding a hidden skill must NOT leak its name into incremental Added skills notice.
    second_msg = asyncio.run(
        available_skills_attachment_for(session, get_available_skills_for_session_fn=lambda _s: [visible_skill, loaded])
    )
    assert second_msg is None

    # Explicit activation includes sampled companion files
    block = _format_skill_block_str(loaded, "body", explicit=True)
    assert "<companion-files>" in block
    assert "scripts/deploy.sh" in block

    # 2% context-window budget gracefully degrades large catalogs
    many_loader = SkillLoader()
    for i in range(60):
        s = Skill(
            name=f"skill-{i:02d}",
            description="x" * 200,
            location="user",
            skill_path=tmp_path / f"skill-{i:02d}" / "SKILL.md",
            base_dir=tmp_path / f"skill-{i:02d}",
        )
        many_loader.loaded_skills[s.name] = s
    # Small context_limit=60_000 -> 2% * 4 = 4800 chars; 60 * 240 = 14400 chars -> drops descriptions
    xml_out = many_loader.get_skills_xml(context_limit=60_000)
    assert "xxxx" not in xml_out
    assert 'name="skill-00"' in xml_out


def test_prompt_templates_expansion_and_append_system(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    prompts_dir = tmp_path / ".klaude" / "prompts"
    prompts_dir.mkdir(parents=True)
    (prompts_dir / "review.md").write_text(
        "Review $1 focusing on ${2:-correctness}. Extra: ${@:3}",
        encoding="utf-8",
    )
    # An unrelated non-UTF-8 template file must NOT break loading valid templates.
    (prompts_dir / "broken.md").write_bytes(b"\xff\xfe\x00invalid")

    assert parse_command_args('src/a.py "edge cases" extra1 extra2') == ["src/a.py", "edge cases", "extra1", "extra2"]
    assert substitute_template_args("A=$1 B=${2:-def} C=$@", ["x"]) == "A=x B=def C=x"
    assert discover_prompt_templates(work_dir=tmp_path)["review"].location == "project"

    expanded = expand_prompt_template('/review src/app.py "race conditions" p1 p2', work_dir=tmp_path)
    assert expanded == "Review src/app.py focusing on race conditions. Extra: p1 p2"
    # Skill syntax is untouched
    assert expand_prompt_template("/skill:review foo", work_dir=tmp_path) == "/skill:review foo"

    # APPEND_SYSTEM.md support
    (tmp_path / ".klaude" / "APPEND_SYSTEM.md").write_text("Custom team addendum.", encoding="utf-8")
    sys_prompt = load_system_prompt("gpt-5.4", work_dir=tmp_path)
    assert "Custom team addendum." in sys_prompt


def test_manage_tasks_send_action_routes_to_child_agent_and_blocks_stopping(tmp_path: Path) -> None:
    sent: list[tuple[str, str, str]] = []

    async def _send_agent(
        task: BackgroundTaskSnapshot, _work_dir: Path, text: str
    ) -> tuple[BackgroundTaskSnapshot, str]:
        assert task.ref.session_id is not None
        sent.append((task.ref.session_id, task.ref.task_id, text))
        return task, f"Steered {task.ref.task_id}"

    async def _noop_stop(_ref: TaskReference) -> None:
        return None

    async def _noop_emit(_event: object) -> None:
        return None

    manager = TaskManager(None, _noop_stop, _noop_emit, send_agent=_send_agent)
    task_id = "0" * 32
    snap = BackgroundTaskSnapshot(
        ref=TaskReference(
            kind="agent",
            owner_session_id="owner1",
            task_id=task_id,
            run_id="r1",
            session_id="child1",
        ),
        status="running",
        description="worker",
        started_at=1.0,
        delivery_id=f"task-result:{task_id}",
    )
    manager._records[task_id] = snap
    manager._loaded.add(("owner1", str(tmp_path.resolve())))

    resp = asyncio.run(
        manager.manage(
            "owner1",
            tmp_path,
            TaskRequest(action="send", task_id=task_id, message="Also update docs."),
        )
    )
    assert sent == [("child1", task_id, "Also update docs.")]
    assert "Steered" in resp.output

    # Stopping tasks must be rejected before calling _send_agent.
    snap.status = "stopping"
    try:
        asyncio.run(
            manager.manage(
                "owner1",
                tmp_path,
                TaskRequest(action="send", task_id=task_id, message="Late steer"),
            )
        )
        raise AssertionError("expected ValueError for stopping task")
    except ValueError as exc:
        assert "stopping" in str(exc)


def test_preserved_user_messages_keeps_continue_and_hides_disabled_skills_from_diff(tmp_path: Path) -> None:
    msgs: list[message.Message] = [
        message.UserMessage(parts=[message.TextPart(text="Continue. Do not deploy.")]),
        message.UserMessage(
            parts=[
                message.TextPart(
                    text="The previous response reached its output token limit. Continue from where it stopped."
                )
            ]
        ),
        message.UserMessage(parts=[message.TextPart(text="child done")], source="task_completion"),
    ]
    assert _extract_preserved_user_messages(msgs) == ["Continue. Do not deploy."]

    from klaude_code.agent.attachments.skills import _mark_skill_listing_loaded

    # Upgrade path: an existing session recorded "manual-only" before it became disable-model-invocation.
    # It must NOT show up as a removed skill in the incremental diff.
    hidden_skill = Skill(
        name="manual-only",
        description="Manual skill",
        skill_path=tmp_path / "manual" / "SKILL.md",
        base_dir=tmp_path / "manual",
        location="project",
        disable_model_invocation=True,
    )
    visible_skill = Skill(
        name="visible",
        description="Visible skill",
        skill_path=tmp_path / "visible" / "SKILL.md",
        base_dir=tmp_path / "visible",
        location="project",
    )
    session = Session(work_dir=tmp_path)
    _mark_skill_listing_loaded(
        session,
        {
            "manual-only": (str(hidden_skill.skill_path), "Manual skill"),
            "visible": (str(visible_skill.skill_path), "Visible skill"),
        },
    )
    result = asyncio.run(
        available_skills_attachment_for(
            session,
            get_available_skills_for_session_fn=lambda _s: [hidden_skill, visible_skill],
        )
    )
    assert result is None
