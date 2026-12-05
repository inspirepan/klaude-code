from typing import Literal

from pydantic import BaseModel

from klaude_code.protocol.tools import SubAgentType


class SubAgentState(BaseModel):
    sub_agent_type: SubAgentType
    sub_agent_desc: str
    sub_agent_prompt: str
    model: str | None = None
    # Resolved absolute path the child runs in; None means the parent's work_dir.
    work_dir: str | None = None
    isolation: Literal["worktree"] | None = None
    fork_context: bool = False
    parent_tool_batch_id: str | None = None
    parent_tool_batch_index: int | None = None
    parent_tool_batch_size: int | None = None


class SubAgentExecutionModel(BaseModel):
    """The candidate a child task runs on after switching its execution client."""

    model_id: str | None
    effort: str | None = None
    model_label: str | None = None


__all__ = ["SubAgentExecutionModel", "SubAgentState"]
