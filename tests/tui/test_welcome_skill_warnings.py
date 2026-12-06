import io
from pathlib import Path

import pytest
from rich.console import Console

from klaude_code.protocol import events
from klaude_code.protocol.llm_param import LLMClientProtocol, LLMConfigParameter
from klaude_code.tui.components.rich.theme import get_theme
from klaude_code.tui.components.welcome import render_welcome, render_welcome_context
from klaude_code.tui.transcript_detail import Detail


def _print_welcome(event: events.WelcomeEvent) -> str:
    out = io.StringIO()
    console = Console(file=out, force_terminal=False, width=200, theme=get_theme().app_theme)
    renderable = render_welcome(event)
    if renderable is not None:
        console.print(renderable)
    return out.getvalue()


def _print_welcome_context(event: events.WelcomeContextEvent, *, width: int = 200) -> str:
    out = io.StringIO()
    console = Console(file=out, force_terminal=False, width=width, theme=get_theme().app_theme)
    renderable = render_welcome_context(event)
    if renderable is not None:
        console.print(renderable)
    return out.getvalue()


def test_render_welcome_shows_skill_warnings_section() -> None:
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo",
        model_id="gpt-demo",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp/project",
        llm_config=llm_config,
        loaded_skill_warnings={
            "project": [
                'skill name "youtube-draft" should match directory name "pi-youtube-draft":\n'
                "- [project] /tmp/project/.claude/skills/pi-youtube-draft/SKILL.md",
                "another warning",
            ]
        },
    )

    output = _print_welcome(event)

    assert "skill warnings" in output
    assert "youtube-draft ≠ pi-youtube-draft  [project] .claude/skills/pi-youtube-draft" in output
    assert "another warning" in output
    assert 'skill name "' not in output
    assert "should match directory name" not in output
    assert "SKILL.md" not in output


def test_render_welcome_shows_duplicate_skill_warning_as_single_line_chain() -> None:
    legacy_user_path = Path.home() / ".klaude/skills/pdf/SKILL.md"
    project_path = Path("/tmp/project/.claude/skills/pdf/SKILL.md")
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo",
        model_id="gpt-demo",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp/project",
        llm_config=llm_config,
        loaded_skill_warnings={
            "project": [f'duplicate "pdf" skill:\n- [user] {legacy_user_path}\n- [project] {project_path} (using this)']
        },
    )

    output = _print_welcome(event)

    assert "pdf  [user] ~/.klaude/skills/pdf → [project] .claude/skills/pdf" in output
    assert 'duplicate "' not in output
    assert "(using this)" not in output
    assert "SKILL.md" not in output
    assert "  • [user]" not in output


def test_render_welcome_merges_same_name_duplicate_warnings_into_one_chain() -> None:
    legacy_user_path = Path.home() / ".klaude/skills/gpt-image-gen/SKILL.md"
    user_path = Path.home() / ".claude/skills/gpt-image-gen/SKILL.md"
    project_path = Path("/tmp/project/.claude/skills/gpt-image-gen/SKILL.md")
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo",
        model_id="gpt-demo",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp/project",
        llm_config=llm_config,
        loaded_skill_warnings={
            "user": [
                f'duplicate "gpt-image-gen" skill:\n- [user] {legacy_user_path}\n- [user] {user_path} (using this)'
            ],
            "project": [
                f'duplicate "gpt-image-gen" skill:\n- [user] {user_path}\n- [project] {project_path} (using this)'
            ],
        },
    )

    output = _print_welcome(event)

    assert (
        "gpt-image-gen  [user] ~/.klaude/skills/gpt-image-gen"
        " → [user] ~/.claude/skills/gpt-image-gen"
        " → [project] .claude/skills/gpt-image-gen"
    ) in output
    # Merged into a single tree leaf
    assert output.count("gpt-image-gen  [user]") == 1


def test_render_welcome_merges_memories_and_skills_into_context_tree() -> None:
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo",
        model_id="gpt-demo",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp",
        llm_config=llm_config,
        loaded_memories={"user": ["/tmp/user.md"], "project": ["/work/project.md"]},
        loaded_skills={"user": ["playwright", "web-search"]},
    )

    output = _print_welcome(event)

    assert "context" in output
    assert "user memory" in output
    assert "project memory" in output
    assert "user skills" in output
    assert "skills" not in output.split("context", 1)[0]
    assert "user.md" in output
    assert "/work/project.md" in output
    assert "playwright" in output
    assert "web-search" in output
    assert "── playwright" not in output


def test_render_welcome_keeps_per_group_multi_column_layout() -> None:
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo",
        model_id="gpt-demo",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp",
        llm_config=llm_config,
        loaded_memories={
            "user": ["/very/long/path/to/a/memory/file/that/should/not/force/skills/to_single_column/user-memory.md"]
        },
        loaded_skills={"user": ["playwright", "web-search", "render-mermaid", "commit"]},
    )

    output = _print_welcome(event)

    assert "user skills" in output
    assert "playwright | web-search" in output or "web-search | render-mermaid" in output


def test_render_welcome_shows_startup_update_and_shortcuts() -> None:
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo-provider",
        model_id="gpt-demo",
        effort="high",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp",
        llm_config=llm_config,
        startup_info=events.WelcomeStartupInfo(
            update_info=events.WelcomeUpdateInfo(
                message="PyPI 9.9.9 available. Current 1.0.0 (PyPI install); run `klaude upgrade`.",
            )
        ),
    )

    output = _print_welcome(event)

    assert "Klaude Code v" in output
    assert "gpt-demo" not in output
    assert "demo-provider" not in output
    assert "effort high" not in output
    assert "update" in output
    assert "PyPI 9.9.9 available." in output
    assert "shortcuts" in output
    assert "├── @ files · / commands · // skills · ! shell" in output
    assert "ctrl-l to change model" in output
    assert "ctrl-o to toggle transcript detail" in output
    assert "? to see all shortcuts" in output
    assert "(this chat)" not in output
    assert "├──" in output


def test_render_welcome_skips_legacy_model_only_event() -> None:
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp",
        llm_config=LLMConfigParameter(protocol=LLMClientProtocol.OPENAI, provider_name="demo", model_id="gpt-demo"),
        show_klaude_code_info=False,
    )

    assert render_welcome(event) is None


def test_expanded_skill_grid_uses_rich_width_and_long_names_get_their_own_space() -> None:
    long_name = "one-" + "extra-long-" * 6 + "skill"
    event = events.WelcomeContextEvent(
        session_id="s1",
        work_dir="/tmp",
        loaded_skills={
            "user": [long_name, "alpha", "bravo", "charlie", "delta"],
            "project": ["local-one", "local-two"],
        },
    )
    wide = _print_welcome_context(event, width=60)
    narrow = _print_welcome_context(event, width=28)
    assert "alpha | bravo | charlie | delta" in wide
    assert "alpha | bravo | charlie | delta" not in narrow
    assert "alpha | bravo" in narrow and "charlie | delta" in narrow
    assert "user skills" in wide and "project skills" in wide and "local-one | local-two" in wide
    assert "…" not in wide and "…" not in narrow


def test_render_welcome_hides_startup_shortcuts_without_startup_info() -> None:
    llm_config = LLMConfigParameter(
        protocol=LLMClientProtocol.OPENAI,
        provider_name="demo",
        model_id="gpt-demo",
    )
    event = events.WelcomeEvent(
        session_id="s1",
        work_dir="/tmp",
        llm_config=llm_config,
    )

    output = _print_welcome(event)

    assert "shortcuts" not in output


def test_render_deferred_context_does_not_repeat_base_welcome() -> None:
    event = events.WelcomeContextEvent(
        session_id="s1",
        work_dir="/tmp/project",
        loaded_skills={"user": ["playwright", "web-search"]},
        loaded_memories={"project": ["/tmp/project/AGENTS.md"]},
    )

    output = _print_welcome_context(event)

    assert "context" in output
    assert "playwright" in output
    assert "AGENTS.md" in output
    assert "Klaude Code" not in output
    assert " via " not in output
    assert "shortcuts" not in output


@pytest.mark.parametrize("deferred", [False, True])
@pytest.mark.parametrize("extra_warning", [False, True])
def test_compact_skills_and_warnings_expand_without_losing_details(deferred: bool, extra_warning: bool) -> None:
    warnings = {
        "user": [
            'duplicate "pdf" skill:\n- [user] /legacy-user/pdf/SKILL.md\n- [user] /user/pdf/SKILL.md (using this)'
        ],
        "project": [
            'duplicate "pdf" skill:\n- [user] /user/pdf/SKILL.md\n- [project] /project/pdf/SKILL.md (using this)'
        ],
    }
    if extra_warning:
        warnings["project"].append("another warning")
    context = events.WelcomeContextEvent(
        session_id="s1",
        work_dir="/project",
        loaded_memories={"user": ["/project/user.md"], "project": ["/project/AGENTS.md"]},
        loaded_skills={"user": ["pdf", "draft"], "project": ["playwright"]},
        loaded_skill_warnings=warnings,
    )
    welcome = events.WelcomeEvent(
        **context.model_dump(exclude={"event_type"}),
        llm_config=LLMConfigParameter(protocol=LLMClientProtocol.OPENAI, provider_name="demo", model_id="gpt-demo"),
    )
    outputs: list[str] = []
    for detail in (Detail.COMPACT, Detail.FULL, Detail.COMPACT):
        out = io.StringIO()
        console = Console(file=out, force_terminal=False, width=200, theme=get_theme().app_theme)
        renderable = (
            render_welcome_context(context, detail=detail) if deferred else render_welcome(welcome, detail=detail)
        )
        assert renderable is not None
        console.print(renderable)
        outputs.append(out.getvalue())

    compact, full, compact_again = outputs
    assert "├── user skills  2 · ctrl-o to expand" in compact
    assert "╰── project skills  1 · ctrl-o to expand" in compact
    for path in ("user.md", "AGENTS.md"):
        assert next(line for line in compact.splitlines() if path in line) == next(
            line for line in full.splitlines() if path in line
        )
    assert "draft" not in compact and "playwright" not in compact
    assert "draft" in full and "playwright" in full
    summary = "2 skill warnings" if extra_warning else "1 skill warning"
    assert f"{summary} · ctrl-o to expand" in compact
    assert "pdf" not in compact
    assert "another warning" not in compact
    assert "pdf  [user] /legacy-user/pdf → [user] /user/pdf → [project] pdf" in full
    assert ("another warning" in full) == extra_warning
    assert "ctrl-o to expand" not in full
    assert compact_again == compact
