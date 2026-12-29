"""Offline Python/native compatibility check. Run with uv run --no-sync --offline python tests/blood/prompts/check.py."""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import itertools
import json
import os
import shutil
import subprocess
import tempfile
from dataclasses import asdict
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[3]
ASSETS = ROOT / "src/klaude_code"
SECRET = "fixture-key-should-not-be-rendered"
BASELINE = "2025-06-30"


def build(stage: Path) -> Path:
    binary = stage / "prompts-test"
    subprocess.run(
        [
            ROOT / "scripts/blood-module",
            "--driver",
            Path(__file__).with_name("driver.blood"),
            binary,
            "config",
            "files",
            "prompts",
        ],
        check=True,
        timeout=180,
    )
    return binary


def run(binary: Path, *requests: dict[str, Any]) -> list[Any]:
    result = subprocess.run(
        [binary], input=json.dumps(requests), text=True, capture_output=True, check=True, timeout=45
    )
    assert SECRET not in result.stdout + result.stderr, "fixture credential leaked"
    assert not result.stderr, result.stderr[:500]
    answers = [json.loads(line) for line in result.stdout.strip().split("\n")]
    assert len(answers) == len(requests)
    return answers


def same(label: str, expected: Any, actual: Any) -> None:
    if expected == actual:
        return
    if isinstance(expected, dict) and isinstance(actual, dict) and expected.keys() == actual.keys():
        for key in expected:
            same(f"{label}.{key}", expected[key], actual[key])
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        for i, (left, right) in enumerate(zip(expected, actual, strict=True)):
            same(f"{label}[{i}]", left, right)
    if not isinstance(expected, str) or not isinstance(actual, str):
        expected = json.dumps(expected, indent=2, sort_keys=True, ensure_ascii=False)
        actual = json.dumps(actual, indent=2, sort_keys=True, ensure_ascii=False)
    diff = difflib.unified_diff(expected.splitlines(True), actual.splitlines(True), "python", "blood", n=1)
    raise AssertionError(f"{label}\n{''.join(diff)[:1800]}")


def write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def configurations() -> list[Any]:
    from klaude_code.config import Config
    from klaude_code.config.config import ModelConfig, ProviderConfig
    from klaude_code.protocol.llm_param import LLMClientProtocol

    def provider(name: str, *models: str, key: str | None = SECRET) -> ProviderConfig:
        return ProviderConfig(
            provider_name=name,
            protocol=LLMClientProtocol.ANTHROPIC,
            api_key=key,
            model_list=[ModelConfig(model_name=model, model_id=model) for model in models],
        )

    primary = provider("primary", "sonnet", "flash")
    return [
        Config(provider_list=[]),
        Config(provider_list=[primary], main_model="sonnet", sub_agent_models={"finder": "flash"}),
        Config(
            provider_list=[
                primary,
                provider("secondary", "sonnet", "flash", "fast"),
                provider("third", "fast", "pro"),
                provider("keyless", "unavailable", key=None),
            ],
            main_model=["unavailable", "sonnet@primary"],
            sub_agent_models={"finder": ["unknown", "flash"], "code-reviewer": ["unavailable", "missing"]},
            sub_agent_model_decision_tree="  Choose the smallest suitable model.  ",
        ),
    ]


def check_profiles(binary: Path, work: Path) -> None:
    from klaude_code.agent import agent_profile, system_prompt
    from klaude_code.cli.skill_guide import build_agent_guide, build_agent_inventory
    from klaude_code.prompts.sub_agents import FORK_CONTEXT_GENERAL_PROMPT, FORK_CONTEXT_WITH_ROLE_PROMPT
    from klaude_code.protocol.sub_agent import iter_sub_agent_profiles
    from klaude_code.protocol.system_prompt import strip_system_prompt_boundary
    from klaude_code.tool import agent_tool, get_registry, get_tool_schemas

    def as_tools(schemas: list[Any]) -> list[dict[str, Any]]:
        tools = []
        for schema in schemas:
            item = schema.model_dump(mode="json", exclude_none=True)
            item["input_schema"] = item.pop("parameters")
            tools.append(item)
        return tools

    configs = configurations()
    for i, config in enumerate(configs):
        actual = run(binary, {"action": "guide", "config": config.model_dump(mode="json")})[0]
        same(f"inventory {i}", build_agent_inventory(config), actual["agents"])
        same(f"guide {i}", build_agent_guide(config), actual["guide"])
    config = configs[-1]
    with patch.object(
        agent_tool, "_model_selection_guide", return_value=agent_tool._build_model_selection_guide(config)
    ):
        registry = as_tools(get_tool_schemas(list(get_registry())))
    actual = run(binary, {"action": "registry", "config": config.model_dump(mode="json")})[0]
    same("full tool registry", registry, actual)

    write(Path.home() / ".klaude/APPEND_SYSTEM.md", "User supplement.\n")
    write(work / ".klaude/APPEND_SYSTEM.md", "\r\nProject supplement.\r\nFollow local conventions.\r\n")
    (work / ".git").mkdir()
    roles = ["main", *(p.name for p in iter_sub_agent_profiles())]
    for profile in iter_sub_agent_profiles():
        expected_identity = FORK_CONTEXT_GENERAL_PROMPT
        if profile.prompt_file:
            expected_identity = FORK_CONTEXT_WITH_ROLE_PROMPT + system_prompt.load_prompt_by_path(profile.prompt_file)
            expected_identity += system_prompt.build_sub_agent_env_info(work)
        response = run(binary, {"action": "fork", "work_dir": str(work), "agent": profile.name})[0]
        same(f"fork identity {profile.name}", f"<system-reminder>{expected_identity}</system-reminder>", response)
    cases = list(
        itertools.product(("claude", "openai/gpt-4.1", "GPT-5.4", "gpt-6.1"), roles, (True, False), (True, False))
    )
    queries = []
    expected = []
    for i, (model, agent, vision, interaction) in enumerate(cases):
        config = configs[i % len(configs)]
        request = {
            "action": "profile",
            "config": config.model_dump(mode="json"),
            "agent": agent,
            "work_dir": str(work),
            "model": {
                "model_id": model,
                "baseline_date": BASELINE,
                "supports_vision": vision,
                "allow_user_interaction": interaction,
            },
        }
        queries.append(request)
        sub = None if agent == "main" else agent
        with patch.object(
            agent_tool, "_model_selection_guide", return_value=agent_tool._build_model_selection_guide(config)
        ):
            schemas = agent_profile.load_agent_tools(
                model, sub, supports_vision=vision, allow_user_interaction=interaction
            )
        system = system_prompt.load_system_prompt(model, sub, schemas, work_dir=work, baseline_date=BASELINE)
        expected.append((system, schemas))
    # A terminal can support forms while its current session is running unattended.
    unattended = queries[1]
    queries.append({**unattended, "model": {**unattended["model"], "allow_user_interaction": True, "unattended": True}})
    expected.append(expected[1])
    queries.append({**queries[-1], "vanilla": True})
    expected.append((agent_profile.VANILLA_SYSTEM_PROMPT, get_tool_schemas(list(agent_profile.VANILLA_TOOLS))))
    for i, (request, result, (system, schemas)) in enumerate(
        zip(queries, run(binary, *queries), expected, strict=True)
    ):
        label = f"profile {i} {request['agent']} {request['model']['model_id']}"
        same(f"{label} system", system, result["system"])
        same(f"{label} stripped", strip_system_prompt_boundary(system), result["stripped"])
        same(f"{label} tools", as_tools(schemas), result["tools"])
    print(
        f"{len(configs)} guides, {len(queries)} profiles and all {len(registry)} registered tool schemas and descriptions match"
    )


def check_sync(binary: Path, stage: Path) -> None:
    from filelock import FileLock

    from klaude_code.skill import builtin_sync

    source = ASSETS / "skill/builtin_skills"
    hashes = {name: builtin_sync._directory_hash(source / name) for name in builtin_sync._NAMES}
    dest = Path.home() / ".klaude/skills"
    manifest = dest / ".builtin-manifest.json"
    dest.mkdir(parents=True)
    # A Python process and native starts must serialize on the very same lock.
    with FileLock(dest / ".builtin-sync.lock"):
        workers = [
            subprocess.Popen([binary], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            for _ in range(4)
        ]
        for worker in workers:
            assert worker.stdin is not None
            worker.stdin.write(b'[{"action":"sync"}]')
            worker.stdin.close()
        try:
            workers[0].wait(timeout=0.2)
        except subprocess.TimeoutExpired:
            pass
        else:
            raise AssertionError("native synchronization ignored the Python file lock")
        assert not manifest.exists()
    for worker in workers:
        assert worker.wait(timeout=10) == 0
        assert worker.stdout is not None and worker.stdout.read().strip() == b"true"
        assert worker.stderr is not None and not worker.stderr.read()
    assert not list(dest.glob(".builtin-skill-*"))
    same("native installation", hashes, json.loads(manifest.read_text()))
    same("installed tree", hashes, {name: builtin_sync._directory_hash(dest / name) for name in hashes})
    before = {p: p.stat().st_mtime_ns for p in dest.rglob("*") if not p.name.endswith(".lock")}
    builtin_sync.sync_builtin_skills()
    run(binary, {"action": "sync"})
    assert all(p.stat().st_mtime_ns == stamp for p, stamp in before.items())

    reverse = stage / "other-home"
    revised = stage / "revised-assets"
    with patch.dict(os.environ, {"HOME": str(reverse)}):
        builtin_sync.sync_builtin_skills()
        other = reverse / ".klaude/skills"
        same("Python installation", manifest.read_text(), (other / manifest.name).read_text())
        run(binary, {"action": "sync"})
        shutil.copytree(source, revised / "skill/builtin_skills")
        edited = "klaude-config/references/memory-files.md"
        update = revised / "skill/builtin_skills" / edited
        write(update, "revised reference\n")
        write(revised / "skill/builtin_skills/klaude-session-logs/SKILL.md", "updated logs\n")
        logs = other / "klaude-session-logs/SKILL.md"
        write(logs, "local edit\n")
        with patch.dict(os.environ, {"KLAUDE_ASSETS": str(revised)}):
            run(binary, {"action": "sync"})
            assert logs.read_text() == "local edit\n" and (other / edited).read_text() == update.read_text()
            shutil.rmtree(other / "klaude-config")
            run(binary, {"action": "sync"})
            assert not (other / "klaude-config").exists()
    print(
        f"{len(hashes)} bundled skills match in both directions, including concurrent starts, upgrade, edit and deletion"
    )


def check_templates(binary: Path, work: Path) -> None:
    from klaude_code.skill import prompt_templates

    prompts = work / ".klaude/prompts"
    write(Path.home() / ".klaude/prompts/review.md", "user version")
    write(Path.home() / ".klaude/prompts/quick.md", "Quick $@")
    write(prompts / "review.md", r"$1|$@|$ARGUMENTS|${2:-fallback}|${@:-all}|${@:2}|${@:3:1}|${@:0:0}|$12|$0")
    (prompts / "broken.md").write_bytes(b"\xff\x00")
    lines = [
        "/quick foo",
        "/skill:review args",
        "//skill:review",
        " /other a",
        "/review",
        "/review a",
        "/review foo 'bar baz' c",
        '/review "" two "three four"',
        r'/review "$1" a\ b "\q"',
        "/review a 'b c",
        "/review \nfirst second\nthird",
        "/review 中文 项目",
        "/review 漢字　引数",
        "/review　全角空格",
        "/review\u00a0换行\n与中文",
        "/review " + " ".join(map(str, range(15))),
    ]
    actual = run(binary, {"action": "templates", "work_dir": str(work), "lines": lines})[0]
    templates = {name: asdict(t) for name, t in prompt_templates.discover_prompt_templates(work_dir=work).items()}
    same("template discovery", json.loads(json.dumps(templates, default=str)), actual["templates"])
    expanded = [prompt_templates.expand_prompt_template(line, work_dir=work) for line in lines]
    same("template expansion", expanded, actual["expanded"])
    print(f"{len(lines)} template expansions match")


def skill(folder: Path, description: str, fields: str = "") -> None:
    write(folder / "SKILL.md", f"---\ndescription: {description}\n{fields}---\nBody for {folder.name}.\n")


def check_catalog(binary: Path, work: Path) -> None:
    from klaude_code.agent.attachments.memory import get_existing_memory_paths_by_location
    from klaude_code.agent.attachments.skills import (
        _build_skills_xml,
        _format_skill_block_str,
        _sort_skills_for_listing,
    )
    from klaude_code.skill.loader import discover_skills_near_paths, get_skill_loader, get_skill_warnings_by_location

    home = Path.home()
    for user_root in [".claude", ".klaude", ".agents", ".config/agents"]:
        skill(home / user_root / "skills/shared", "user scope " + user_root)
    write(home / ".claude/CLAUDE.md", "user memory\n")
    write(home / ".codex/AGENTS.md", "user memory\n")
    write(work / "AGENTS.override.md", "project memory\n")
    write(work / "AGENTS.md", "overridden instructions\n")
    write(work / ".agents/AGENT.md", "rules in .agents\n")
    write(work / "sub/AGENTS.md", "nearby instructions\n")
    write(work / "sub/quoted file", "line one\nline two\nline three\n")
    write(work / "sub/hello.txt", "hello\n")
    skill(work.parent / ".claude/skills/ancestor", "above repository")
    skill(work / ".claude/skills/shared", "project overrides user")
    root = work / ".agents/skills"
    skill(root / "shared", "use project first")
    fields = "license: MIT\nallowed-tools: [Read, Bash]\nmetadata:\n  short-description: short\n  n: 3\n"
    skill(root / "review", "Review: source & 中文 <code>", fields)
    write(root / "review/reference.md", "related file")
    skill(root / "mismatch", "a long name", "name: pack:another\n")
    skill(root / "manual", "manual trigger", "disable-model-invocation: true\n")
    skill(root / ".hidden", "hidden")
    skill(root / "long", "多字节" * 400)
    skill(root / "folded", ">-\n  a first line\n  a second line")
    skill(root / "typed", "yes", "metadata:\n  tags: [cli, skills]\n  published: 2026-12-30\n  active: on\n")
    skill(root / "zero", '""')
    skill(work / "sub/.claude/skills/local", "outer")
    skill(work / "sub/deep/.agents/skills/local", "inner")
    skill(work / "sub/.agents/skills/extra", "sibling")
    skill(work / "sub/.agents/skills/opt-in", "explicit only", "disable-model-invocation: true\n")
    (root / "review/cycle").symlink_to(root, target_is_directory=True)
    paths = [str(work / "sub/hello.txt"), str(work / "sub/deep/path")]
    loader = get_skill_loader(work)
    loaded = _sort_skills_for_listing(list(loader.loaded_skills.values()))
    near = discover_skills_near_paths(paths, work_dir=work)

    def records(skills: list[Any]) -> list[dict[str, Any]]:
        items = [{**asdict(s), "short_description": s.short_description} for s in skills]
        return json.loads(json.dumps(items, default=str))

    for limit, name in [(0, "review"), (1000, "manual"), (20000, "klaude-config"), (1_000_000, "klaude-session-logs")]:
        result = run(
            binary, {"action": "skills", "work_dir": str(work), "context_limit": limit, "paths": paths, "render": name}
        )[0]
        same("skills", records(loaded), result["skills"])
        same("deepest nested skill", records(near)[0], result["nested"][0])
        same(
            "nested skills", records(_sort_skills_for_listing(near)), sorted(result["nested"], key=lambda s: s["name"])
        )
        same("catalog", _build_skills_xml(loaded, context_limit=limit), result["xml"])
        same("warnings", get_skill_warnings_by_location(work), result["warnings"])
        same("memories", get_existing_memory_paths_by_location(work_dir=work), result["memory"])
        requested = loader.loaded_skills[name]
        block = _format_skill_block_str(requested, requested.skill_path.read_text(), explicit=True, work_dir=work)
        same(f"render {name}", block, result["rendered"])
    print(f"{len(loaded)} static and {len(near)} nested skills, four XML budgets, warnings and memory paths match")


async def check_attachments(binary: Path, work: Path) -> None:
    from klaude_code.agent.agent_profile import load_agent_attachments
    from klaude_code.agent.attachments.collection import AttachmentUserInputs, collect_attachments
    from klaude_code.agent.attachments.state import reset_attachment_loaded_flags
    from klaude_code.protocol import message
    from klaude_code.protocol.models import FileStatus
    from klaude_code.session import Session

    def data(item: Any) -> dict[str, Any]:
        return item.model_dump(mode="json", exclude_none=True, exclude={"id", "created_at", "response_id"})

    def ordered(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        # os.walk follows host enumeration order. Blood returns sorted directory entries.
        for entry in items:
            ui = entry.get("ui_extra", {}).get("items", [])
            positions = [i for i, item in enumerate(ui) if item["type"] == "skill_discovered"]
            discoveries = sorted((ui[i] for i in positions), key=lambda item: item["name"])
            for i, item in zip(positions, discoveries, strict=True):
                ui[i] = item
        return items

    session = Session(work_dir=work, created_at=12345678.0, unattended=True)
    meta = {"id": session.id, "work_dir": str(work), "created_at": session.created_at, "unattended": True}
    count = 0

    async def step(label: str, text: str, *, source: Any = None, refresh: bool = False) -> None:
        nonlocal count
        inputs = [message.UserMessage(parts=message.text_parts_from_str(text), source=source)]
        session.conversation_history.extend(inputs)
        history = [data(item) for item in session.conversation_history]
        result = run(
            binary,
            {
                "action": "attachments",
                "meta": {**meta, "refresh_attachments": refresh},
                "history": history,
                "inputs": [data(item) for item in inputs],
            },
        )[0]
        original = await collect_attachments(
            session, load_agent_attachments(), user_inputs=AttachmentUserInputs(messages=inputs, refresh=refresh)
        )
        messages = [data(item) for item in original]
        same(f"{label} messages", ordered(messages), ordered(result["messages"]))
        native = {path: FileStatus.model_validate(status) for path, status in result["file_tracker"].items()}
        same(f"{label} tracked paths", sorted(session.file_tracker), sorted(native))
        for path, status in session.file_tracker.items():
            same(
                f"{label} tracker {path}",
                status.model_dump(exclude={"mtime"}),
                native[path].model_dump(exclude={"mtime"}),
            )
        meta["file_tracker"] = result["file_tracker"]
        session.conversation_history.extend(original)
        count += 1

    await step("operator", '请看@sub/hello.txt， @"sub/quoted file#L2" /skill:review //skill:manual')
    await step("repeat", "@sub/hello.txt /skill:review")
    await step("peer", "@sub /skill:local", source="peer_message")
    await step("explicit", "/skill:local /skill:pack:another")
    await step("refresh", "@sub/hello.txt /skill:review", refresh=True)
    skill(work / ".agents/skills/review", "updated description")
    write(work / "AGENTS.override.md", "changed project memory\n")
    await step("updates", "/skill:review")
    rules = "# Rules\n" + "".join(f"- rule {i}\n" for i in range(80))
    write(work / "AGENTS.override.md", rules)
    await step("large replacement", "continue")
    write(work / "AGENTS.override.md", rules + "- next\n")
    await step("diff", "continue")
    write(work / "AGENTS.override.md", rules + "- next\n- last\n")
    await step("consecutive diff", "continue")
    await step("nonempty folder", "@sub")
    await step("folder", "@sub/deep")
    (work / "sub/hello.txt").touch()
    await step("mtime only", "@sub/hello.txt")
    image = work / "tiny.png"
    image.write_bytes(
        base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAAbitOmMAAAAASUVORK5CYII=")
    )
    await step("image reference", "@tiny.png")
    session.conversation_history.clear()
    reset_attachment_loaded_flags(session.file_tracker)
    reset = run(binary, {"action": "reset", "file_tracker": meta["file_tracker"]})[0]
    same(
        "compaction",
        {p: s.model_dump(exclude={"mtime"}) for p, s in session.file_tracker.items()},
        {p: FileStatus.model_validate(s).model_dump(exclude={"mtime"}) for p, s in reset.items()},
    )
    meta["file_tracker"] = reset
    await step("post-compaction", "/skill:manual", refresh=True)
    print(f"{count} attachment batches match including UI metadata and persisted tracker fields")


async def check_auto_memory(binary: Path, stage: Path) -> None:
    from klaude_code.agent.attachments import memory
    from klaude_code.session import Session

    work = stage / "second-project"
    work.mkdir()
    index = memory.get_auto_memory_path(work)
    summary = index.with_name("memory_summary.md")
    state = index.with_name("consolidation_state.json")
    other = memory.get_claude_code_auto_memory_path(work)

    async def compare(label: str) -> None:
        session = Session(work_dir=work)
        expected = await memory.memory_attachment(session)
        assert expected is not None
        meta = {"id": session.id, "work_dir": str(work), "created_at": session.created_at}
        result = run(binary, {"action": "attachments", "meta": meta})[0]
        fields = expected.model_dump(mode="json", exclude_none=True, exclude={"id", "created_at", "response_id"})
        same(f"auto memory {label}", fields, result["messages"][0])

    write(index, "".join(f"remember {n}\n" for n in range(220)))
    write(other, "Claude memory\n")
    await compare("legacy index and Claude memory")
    write(summary, "v1\n\n中文概要 and English notes " * 1000)
    await compare("consolidated summary")
    write(summary, "old version")
    write(
        state,
        json.dumps(
            {"last_phase2_fingerprint": "", "last_phase2_index_sha": hashlib.sha256(index.read_bytes()).hexdigest()}
        ),
    )
    await compare("expired index")
    write(index, "manually edited\n")
    await compare("manual index")
    write(state, json.dumps({"work_dir": str(work.parent)}))
    write(memory.get_auto_memory_path(work), "isolated project data\n")
    await compare("workspace collision")
    print("Five automatic memory and workspace isolation cases match")


def check_native(binary: Path, stage: Path) -> None:
    home = stage / "home"
    work = stage / "repo"
    home.mkdir()
    # Import the reference implementation only after credentials and HOME are isolated.
    with patch.dict(os.environ, {"HOME": str(home), "PATH": "/usr/bin:/bin", "KLAUDE_ASSETS": str(ASSETS)}, clear=True):
        check_sync(binary, stage)
        check_profiles(binary, work)
        check_templates(binary, work)
        check_catalog(binary, work)
        asyncio.run(check_attachments(binary, work))
        asyncio.run(check_auto_memory(binary, stage))
        with patch.dict(os.environ, {"PATH": str(stage / "empty-bin")}):
            cases = [
                {"action": "sync"},
                {"action": "profile", "agent": "main", "work_dir": str(work), "model": {"model_id": "gpt-5.4"}},
                {"action": "skills", "work_dir": str(work)},
            ]
            synced, profile, catalog = run(binary, *cases)
            assert synced and profile["system"] and len(profile["tools"]) == 12 and catalog["skills"]
        print("Native entry points work with no binaries on PATH")


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="klaude-prompts-") as temp:
        stage = Path(temp).resolve()
        check_native(build(stage), stage)


if __name__ == "__main__":
    main()
