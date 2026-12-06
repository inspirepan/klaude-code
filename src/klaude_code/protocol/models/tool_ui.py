from __future__ import annotations

from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, Field, JsonValue

from klaude_code.protocol.models.cache_warming import CacheWarmingStatus
from klaude_code.protocol.models.task_metadata import TaskMetadata
from klaude_code.protocol.models.todo import TodoItem
from klaude_code.protocol.models.usage import Usage
from klaude_code.protocol.shell_task import ShellTaskSnapshot


class TodoUIExtra(BaseModel):
    todos: list[TodoItem]
    new_completed: list[str]


class ToolSideEffect(str, Enum):
    TODO_CHANGE = "todo_change"


class DiffSpan(BaseModel):
    op: Literal["equal", "insert", "delete"]
    text: str


class DiffLine(BaseModel):
    kind: Literal["ctx", "add", "remove", "gap"]
    old_line_no: int | None = None
    new_line_no: int | None = None
    spans: list[DiffSpan]


class DiffFileDiff(BaseModel):
    file_path: str
    move_path: str | None = None
    lines: list[DiffLine]
    stats_add: int = 0
    stats_remove: int = 0
    change_type: Literal["add", "update", "delete"] = "update"


class DiffUIExtra(BaseModel):
    type: Literal["diff"] = "diff"
    files: list[DiffFileDiff]
    raw_unified_diff: str | None = None


class TodoListUIExtra(BaseModel):
    type: Literal["todo_list"] = "todo_list"
    todo_list: TodoUIExtra


class SessionIdUIExtra(BaseModel):
    type: Literal["session_id"] = "session_id"
    session_id: str


class ImageUIExtra(BaseModel):
    type: Literal["image"] = "image"
    file_path: str


class BashUIExtra(BaseModel):
    type: Literal["bash"] = "bash"
    exit_code: int


class WebSearchUIExtra(BaseModel):
    type: Literal["web_search"] = "web_search"
    provider: str


class ShellTaskUIExtra(BaseModel):
    type: Literal["shell_task"] = "shell_task"
    action: Literal["list", "output", "wait", "stop"]
    tasks: list[ShellTaskSnapshot]
    output: str | None = None
    next_offset: int | None = None
    truncated: bool = False


class ControlUIExtra(BaseModel):
    """Internal control payload, separate from the model-facing text."""

    type: Literal["control"] = "control"
    data: dict[str, JsonValue]


class MarkdownDocUIExtra(BaseModel):
    type: Literal["markdown_doc"] = "markdown_doc"
    file_path: str
    content: str


class ReadPreviewLine(BaseModel):
    line_no: int
    content: str


class ReadPreviewUIExtra(BaseModel):
    type: Literal["read_preview"] = "read_preview"
    lines: list[ReadPreviewLine]
    remaining_lines: int


class AskUserQuestionSummaryItem(BaseModel):
    question: str
    summary: str
    answered: bool


class AskUserQuestionSummaryUIExtra(BaseModel):
    type: Literal["ask_user_question_summary"] = "ask_user_question_summary"
    items: list[AskUserQuestionSummaryItem]


def _empty_task_metadata_list() -> list[TaskMetadata]:
    return []


class SessionStatsUIExtra(BaseModel):
    type: Literal["session_stats"] = "session_stats"
    events_file_path: str
    session_id: str
    user_messages_count: int
    assistant_messages_count: int
    tool_calls_count: int
    tool_results_count: int
    total_messages_count: int
    usage: Usage
    task_count: int
    by_model: list[TaskMetadata] = Field(default_factory=_empty_task_metadata_list)
    main_agent_by_model: list[TaskMetadata] = Field(default_factory=_empty_task_metadata_list)
    sub_agent_runs: list[TaskMetadata] = Field(default_factory=_empty_task_metadata_list)
    cache_warm_usage: list[Usage] = Field(default_factory=list)
    cache_warming: CacheWarmingStatus | None = None


MultiUIExtraItem = (
    BashUIExtra
    | WebSearchUIExtra
    | ShellTaskUIExtra
    | ControlUIExtra
    | DiffUIExtra
    | TodoListUIExtra
    | SessionIdUIExtra
    | ImageUIExtra
    | MarkdownDocUIExtra
    | SessionStatsUIExtra
    | ReadPreviewUIExtra
    | AskUserQuestionSummaryUIExtra
)


class MultiUIExtra(BaseModel):
    """A container UIExtra that can render multiple UI blocks for a single tool result."""

    type: Literal["multi"] = "multi"
    items: list[MultiUIExtraItem]


ToolResultUIExtra = Annotated[
    BashUIExtra
    | WebSearchUIExtra
    | ShellTaskUIExtra
    | ControlUIExtra
    | DiffUIExtra
    | TodoListUIExtra
    | SessionIdUIExtra
    | ImageUIExtra
    | MarkdownDocUIExtra
    | SessionStatsUIExtra
    | AskUserQuestionSummaryUIExtra
    | MultiUIExtra
    | ReadPreviewUIExtra,
    Field(discriminator="type"),
]

__all__ = [
    "AskUserQuestionSummaryItem",
    "AskUserQuestionSummaryUIExtra",
    "BashUIExtra",
    "ControlUIExtra",
    "DiffFileDiff",
    "DiffLine",
    "DiffSpan",
    "DiffUIExtra",
    "ImageUIExtra",
    "MarkdownDocUIExtra",
    "MultiUIExtra",
    "MultiUIExtraItem",
    "ReadPreviewLine",
    "ReadPreviewUIExtra",
    "SessionIdUIExtra",
    "SessionStatsUIExtra",
    "ShellTaskUIExtra",
    "TodoListUIExtra",
    "TodoUIExtra",
    "ToolResultUIExtra",
    "ToolSideEffect",
    "WebSearchUIExtra",
]
