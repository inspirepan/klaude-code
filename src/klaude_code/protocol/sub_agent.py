from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from klaude_code.prompts.sub_agents import (
    FINDER_SUMMARY,
    FORK_CONTEXT_SUMMARY,
    GENERAL_PURPOSE_SUMMARY,
    MAINTENANCE_REVIEW_SUMMARY,
    REVIEW_SUMMARY,
)
from klaude_code.protocol import tools
from klaude_code.protocol.models import TaskFileChange, TaskMetadata


@dataclass
class SubAgentResult:
    task_result: str
    session_id: str
    error: bool = False
    task_metadata: TaskMetadata | None = None
    task_id: str | None = None
    status: Literal["completed", "failed", "stopped", "lost"] | None = None
    file_changes: list[TaskFileChange] | None = None


@dataclass(frozen=True)
class SubAgentProfile:
    """Metadata describing a sub agent and how it integrates with the system."""

    name: str  # e.g., "general-purpose", "finder"
    prompt_file: str = ""  # Path relative to klaude_code package
    tool_set: tuple[str, ...] = ()
    invoker_summary: str = ""  # Short description shown under Agent tool supported types
    use_main_prompt: bool = False  # Use the main agent's full system prompt instead of prompt_file
    fork_context: bool = False  # Inherit the parent agent's conversation history
    active_form: str = ""  # Active form for spinner status (e.g., "Tasking", "Finding")


_PROFILES: dict[str, SubAgentProfile] = {}


def register_sub_agent(profile: SubAgentProfile) -> None:
    if profile.name in _PROFILES:
        raise ValueError(f"Duplicate sub agent profile: {profile.name}")
    _PROFILES[profile.name] = profile


def get_sub_agent_profile(sub_agent_type: tools.SubAgentType) -> SubAgentProfile:
    try:
        return _PROFILES[sub_agent_type]
    except KeyError as exc:
        raise KeyError(f"Unknown sub agent type: {sub_agent_type}") from exc


def iter_sub_agent_profiles() -> list[SubAgentProfile]:
    return list(_PROFILES.values())


def get_all_names() -> list[str]:
    return list(_PROFILES.keys())


def is_sub_agent_tool(tool_name: str) -> bool:
    return tool_name == tools.AGENT


_READ_ONLY_REVIEW_TOOLS = (
    tools.BASH,
    tools.MANAGE_SHELL,
    tools.MANAGE_TASKS,
    tools.LIST_PEERS,
    tools.MESSAGE_PEER,
    tools.READ,
)

for _profile in (
    SubAgentProfile(
        name="finder",
        prompt_file="prompts/sub_agents/prompt-sub-agent-finder.md",
        tool_set=_READ_ONLY_REVIEW_TOOLS,
        invoker_summary=FINDER_SUMMARY,
        active_form="Finding",
    ),
    SubAgentProfile(
        name="general-purpose",
        tool_set=(
            *_READ_ONLY_REVIEW_TOOLS,
            tools.EDIT,
            tools.WRITE,
            tools.WEB_FETCH,
            tools.WEB_SEARCH,
            tools.ASK_USER_QUESTION,
        ),
        invoker_summary=GENERAL_PURPOSE_SUMMARY,
        use_main_prompt=True,
        active_form="Tasking",
    ),
    SubAgentProfile(
        name="general-purpose-fork-context",
        invoker_summary=FORK_CONTEXT_SUMMARY,
        use_main_prompt=True,
        fork_context=True,
        active_form="Tasking",
    ),
    SubAgentProfile(
        name="code-maintenance-reviewer",
        prompt_file="prompts/sub_agents/prompt-sub-agent-maintenance-review.md",
        tool_set=_READ_ONLY_REVIEW_TOOLS,
        invoker_summary=MAINTENANCE_REVIEW_SUMMARY,
        active_form="Reviewing",
    ),
    SubAgentProfile(
        name="code-reviewer",
        prompt_file="prompts/sub_agents/prompt-sub-agent-review.md",
        tool_set=_READ_ONLY_REVIEW_TOOLS,
        invoker_summary=REVIEW_SUMMARY,
        active_form="Reviewing",
    ),
):
    register_sub_agent(_profile)
