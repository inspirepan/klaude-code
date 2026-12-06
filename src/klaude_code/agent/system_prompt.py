from __future__ import annotations

import datetime
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache
from importlib.resources import files
from pathlib import Path

from klaude_code.const import find_git_repo_root, find_jj_workspace_root
from klaude_code.prompts.sub_agents import SUB_AGENT_RESULT_PROMPT
from klaude_code.protocol import llm_param, model_id, tools
from klaude_code.protocol.sub_agent import get_sub_agent_profile
from klaude_code.protocol.system_prompt import (
    SYSTEM_PROMPT_DYNAMIC_BOUNDARY,
)
from klaude_code.protocol.system_prompt import (
    split_system_prompt_for_cache as _split_system_prompt_for_cache,
)
from klaude_code.protocol.system_prompt import (
    strip_system_prompt_boundary as _strip_system_prompt_boundary,
)

split_system_prompt_for_cache = _split_system_prompt_for_cache
strip_system_prompt_boundary = _strip_system_prompt_boundary

COMMAND_DESCRIPTIONS: dict[str, str] = {
    "rg": "ripgrep - fast text search",
    "fd": "simple and fast alternative to find",
    "tree": "directory listing as a tree",
    "sg": "ast-grep - AST-aware code search",
    "jq": "command-line JSON processor",
    "jj": "jujutsu - Git-compatible version control system",
}

#
# Guidance that belongs to a single tool lives in that tool's own description, not here.
# This section is only for cross-tool orchestration: which tool to reach for, and what to
# do after a tool returns.
#

PARALLEL_TOOL_CALLS_INST = """- Parallelize independent tool calls in a single message whenever possible."""

PREFER_TOOL_OVER_SPECULATION_INST = (
    "- Never propose changes to or answer questions about code you haven't read. When your information about "
    "the codebase is incomplete, open a file or run a tool instead of speculating."
)

BASH_SPECIALIZED_TOOL_INST = """- Use specialized file tools for reads/edits instead of Bash fallbacks."""

AGENT_FINDER_INST = (
    '- Delegate codebase searches to `Agent` with `type="finder"`. Search directly only when you already know the '
    "file, or when one exact identifier will match in one place; every other codebase question goes to finder. "
    "When a task starts in unfamiliar code and you cannot name the files involved, launch one finder per question "
    "(where X lives, who calls Y, how Z is wired) in a single message, then Read only what it points to. Switch to "
    "finder the moment a direct search misses or returns more hits than you will read. Every grep hit and file you "
    "open yourself is context you carry forward; a finder call costs one summary. Once delegated, wait for the "
    "result; do not repeat the search yourself."
)

EDIT_VALIDATION_LOOP_INST = (
    "- After making changes, run the most relevant validation available: targeted unit tests for the changed behavior, "
    "type checks or linters when applicable, build checks for affected packages, or a minimal smoke command when full "
    "validation is too expensive. If validation cannot be run in this environment, say so and describe the next best check."
)

AGENT_REVIEW_INST = (
    "- Before you report a code change as done -- once the change is complete and your own validation passes, or "
    'you have established it cannot run here -- launch `Agent` with `type="code-reviewer"` on the diff of this '
    "task. This applies to every change that alters behavior, however small; changes a sub-agent made on your "
    "behalf count as yours. Skip it only for mechanical or self-evidently correct edits, even when they span many "
    "files: typo fixes, renames, comment or doc edits, single-value config edits, and code the user called a "
    "throwaway experiment. A task with no edits of your own -- an answer, a diagnosis, a read-only investigation "
    "-- has nothing to review; never launch a reviewer on changes you did not make. The review is part of "
    "verifying the change, not extra scope. You wrote the code, so "
    "you share its blind spots; re-reading your own diff is not a review. The reviewer starts from a fresh "
    "context with only the diff and is told to assume the code is wrong -- that separation finds the bugs a "
    "self-check misses. One review pass per task is the norm. Treat findings as claims to check against the code, "
    "not as orders: fix the confirmed ones that fall within your change and validate the fixes yourself. "
    "Report unresolved or rejected findings only when they materially affect the result or require a user decision; "
    "summarize their impact and reasoning instead of recounting the internal review. A second pass is warranted only when the "
    "fixes themselves added substantial new logic rather than line-level corrections, and there is never a third."
)

EXTERNAL_REFS_INST = """- Pull in external references when uncertainty or risk is meaningful: unclear APIs/behavior, security-sensitive flows, migrations, performance-critical paths, or best-in-class patterns proven in open source or other language ecosystems. Prefer official docs first, then source."""


@cache
def load_prompt_by_path(prompt_path: str) -> str:
    """Load and cache a prompt file path relative to klaude_code package."""

    return files("klaude_code").joinpath(prompt_path).read_text(encoding="utf-8").strip()


def load_main_base_prompt(model_name: str) -> str:
    """Load base prompt content for main agents.

    Routes to model-family-specific prompts when available.
    """

    if model_id.is_gpt5_plus_model(model_name):
        return load_prompt_by_path("prompts/system/base-system-prompt-gpt.md")
    return load_prompt_by_path("prompts/system/base-system-prompt.md")


def build_dynamic_tool_strategy_prompt(available_tools: list[llm_param.ToolSchema]) -> str:
    """Build tool strategy guidance based on currently available tools."""

    tool_name_set = {tool_schema.name for tool_schema in available_tools}

    strategy_lines: list[str] = [
        PARALLEL_TOOL_CALLS_INST,
        PREFER_TOOL_OVER_SPECULATION_INST,
        EXTERNAL_REFS_INST,
    ]

    if tools.BASH in tool_name_set:
        strategy_lines.append(BASH_SPECIALIZED_TOOL_INST)

    if tools.MESSAGE_PEER in tool_name_set:
        strategy_lines.append(
            "- Delegate with Agent and track with ManageTasks, not Bash klaude run/send. MessagePeer is for coordination you cannot resolve yourself; most work needs no peer messages."
        )

    has_edit_tool = tools.EDIT in tool_name_set or tools.WRITE in tool_name_set or tools.APPLY_PATCH in tool_name_set

    if tools.AGENT in tool_name_set:
        strategy_lines.append(AGENT_FINDER_INST)
        strategy_lines.append(
            "- Agent starts background work. Use ManageTasks wait when a required result has not arrived. Use an automatically delivered complete report directly; no output call is needed. New input interrupts only the wait, not the child. When only waiting remains, you may end your turn: a finished agent's report starts the next one."
        )

    if has_edit_tool:
        strategy_lines.append(EDIT_VALIDATION_LOOP_INST)

    # Self-review needs both: something to review (edit tools) and a reviewer to launch (Agent).
    # Dedicated-prompt sub-agents never see this and plain general-purpose sub-agents lack the Agent
    # tool; fork-context sub-agents inherit both, so their identity switch tells them to leave
    # review to the parent.
    if tools.AGENT in tool_name_set and has_edit_tool:
        strategy_lines.append(AGENT_REVIEW_INST)

    lines = ["", "", "# Using your tools"]
    lines.extend(strategy_lines)
    return "\n".join(lines)


def build_main_system_prompt(model_name: str, available_tools: list[llm_param.ToolSchema]) -> str:
    """Build main-agent system prompt from base prompt plus dynamic tool strategy."""

    base_prompt = load_main_base_prompt(model_name)
    return base_prompt + build_dynamic_tool_strategy_prompt(available_tools)


def _get_available_commands() -> list[str]:
    """Return list of available bash commands with descriptions."""
    return [f"{cmd}: {desc}" for cmd, desc in COMMAND_DESCRIPTIONS.items() if shutil.which(cmd) is not None]


def build_sub_agent_env_info(work_dir: Path) -> str:
    """Build environment info block for sub-agents, appended at the end of their prompt."""
    workspace_root = find_jj_workspace_root(work_dir=work_dir) or find_git_repo_root(work_dir=work_dir) or work_dir
    available_commands = _get_available_commands()

    env_lines: list[str] = [
        "",
        "",
        "# Environment",
        f"Working directory: {work_dir}",
        f"Workspace root: {workspace_root}",
    ]

    if available_commands:
        env_lines.append("These are efficient bash commands installed in the current environment:")
        for cmd in available_commands:
            env_lines.append(f"- {cmd}")

    return "\n".join(env_lines)


_baseline_date_ctx: ContextVar[str | None] = ContextVar("system_prompt_baseline_date", default=None)


@contextmanager
def with_baseline_date(date: str | None) -> Iterator[None]:
    """Bind a frozen session baseline date for system prompt construction."""
    token = _baseline_date_ctx.set(date)
    try:
        yield
    finally:
        _baseline_date_ctx.reset(token)


def _build_env_info(model_name: str, work_dir: Path, *, baseline_date: str | None = None) -> str:
    """Build environment info section with frozen session baseline values."""

    today = baseline_date or _baseline_date_ctx.get() or datetime.datetime.now().strftime("%Y-%m-%d")
    jj_root = find_jj_workspace_root(work_dir=work_dir)
    git_root = find_git_repo_root(work_dir=work_dir) if jj_root is None else None
    is_missing_dir = not work_dir.exists()
    is_empty_dir = not is_missing_dir and not any(work_dir.iterdir())

    available_commands = _get_available_commands()

    cwd_display = (
        f"{work_dir} (not found)" if is_missing_dir else f"{work_dir} (empty)" if is_empty_dir else str(work_dir)
    )
    repo_line = (
        f"Current directory is a jj repo (root: {jj_root})"
        if jj_root is not None
        else (
            f"Current directory is a git repo (root: {git_root})"
            if git_root is not None
            else "Current directory is not a jj or git repo (Exercise caution when modifying files; back up when necessary)"
        )
    )

    env_lines: list[str] = [
        "",
        "",
        "# Environment",
        "Here is useful information about the environment you are running in:",
        "<env>",
        f"Working directory: {cwd_display}",
        f"Today's Date: {today}",
        repo_line,
        f"You are powered by the model: {model_name}",
    ]

    if available_commands:
        env_lines.append(
            "These are efficient bash commands installed in the current environment (use with `Bash` tool):"
        )
        for command in available_commands:
            env_lines.append(f"- {command}")

    env_lines.append("</env>")
    return "\n".join(env_lines)


def _load_optional_append_system(work_dir: Path) -> str:
    """Load optional user/project APPEND_SYSTEM.md addendum (project overrides user)."""
    for candidate in (work_dir / ".klaude" / "APPEND_SYSTEM.md", Path.home() / ".klaude" / "APPEND_SYSTEM.md"):
        try:
            if candidate.is_file():
                text = candidate.read_text(encoding="utf-8").strip()
                if text:
                    return "\n\n" + text
        except (OSError, UnicodeDecodeError):
            continue
    return ""


def load_system_prompt(
    model_name: str,
    sub_agent_type: tools.SubAgentType | None = None,
    available_tools: list[llm_param.ToolSchema] | None = None,
    *,
    work_dir: Path,
    baseline_date: str | None = None,
) -> str:
    """Get system prompt content for the given model and sub-agent type."""

    # Sub-agents with their own dedicated prompt get a minimal system prompt
    if sub_agent_type is not None:
        profile = get_sub_agent_profile(sub_agent_type)
        if not profile.use_main_prompt:
            base_prompt = load_prompt_by_path(profile.prompt_file)
            return base_prompt + "\n\n" + SUB_AGENT_RESULT_PROMPT + build_sub_agent_env_info(work_dir)

    # Main agent prompt path (also used by sub-agents with use_main_prompt=True)
    base_prompt = build_main_system_prompt(model_name, available_tools or [])
    git_hygiene_prompt = "\n\n" + load_prompt_by_path("prompts/system/git-workspace-hygiene-prompt.md")
    conventions_prompt = "\n\n" + load_prompt_by_path("prompts/system/following-conventions-prompt.md")
    visual_prompt = "\n\n" + load_prompt_by_path("prompts/system/visual-explanation-prompt.md")
    append_prompt = _load_optional_append_system(work_dir)
    if baseline_date is None:
        dynamic_prompt = _build_env_info(model_name, work_dir)
    else:
        dynamic_prompt = _build_env_info(model_name, work_dir, baseline_date=baseline_date)

    return (
        base_prompt
        + git_hygiene_prompt
        + conventions_prompt
        + visual_prompt
        + append_prompt
        + ("\n\n" + SUB_AGENT_RESULT_PROMPT if sub_agent_type is not None else "")
        + f"\n\n{SYSTEM_PROMPT_DYNAMIC_BOUNDARY}"
        + dynamic_prompt
    )
