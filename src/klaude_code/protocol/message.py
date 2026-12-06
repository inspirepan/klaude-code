"""Models for LLM API input and response items.

History is persisted as HistoryEvent (messages + error/task metadata).
Streaming-only items are emitted at runtime but never persisted.
"""

import math
import re
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Annotated, Any, Literal, cast
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator, model_validator

from klaude_code.protocol.background_task import TaskResponse, TaskResultPage
from klaude_code.protocol.models import (
    AssistantPhase,
    DeveloperUIExtra,
    StopReason,
    TaskFileChange,
    TaskMetadata,
    TaskMetadataItem,
    ToolResultUIExtra,
    ToolSideEffect,
    ToolStatus,
    Usage,
)
from klaude_code.protocol.models.sub_agent import SubAgentExecutionModel
from klaude_code.protocol.peer import PeerMessage
from klaude_code.protocol.shell_task import ShellTaskSnapshot

# Stream items


class ToolCallStartDelta(BaseModel):
    """Transient streaming signal when LLM starts a tool call.

    This is NOT persisted to conversation history. Used only for
    real-time UI feedback (e.g., "Calling Bash …").
    """

    response_id: str | None = None
    call_id: str
    name: str
    created_at: datetime = Field(default_factory=datetime.now)


class AssistantTextDelta(BaseModel):
    response_id: str | None = None
    content: str
    created_at: datetime = Field(default_factory=datetime.now)


class ThinkingTextDelta(BaseModel):
    response_id: str | None = None
    content: str
    created_at: datetime = Field(default_factory=datetime.now)


MAX_RETRY_AFTER_S = 60.0


class StreamErrorItem(BaseModel):
    error: str
    error_kind: str | None = None
    status_code: int | None = None
    retry_after_s: float | None = None
    retryable: bool | None = None
    had_reasoning: bool = False
    created_at: datetime = Field(default_factory=datetime.now)

    @classmethod
    def from_provider_error(
        cls,
        error: str,
        *,
        status_code: int | None = None,
        code: str | None = None,
        retry_after: str | None = None,
        had_reasoning: bool = False,
    ) -> "StreamErrorItem":
        normalized_code = code.casefold() if code else None
        match status_code, normalized_code:
            case (401 | 403, _) | (_, "authentication_error" | "permission_denied"):
                kind, retryable = "auth", False
            case _, (
                "insufficient_quota"
                | "credit_balance_exhausted"
                | "organization_spend_limit_exceeded"
                | "usage_not_included"
                | "budget_reached"
            ):
                kind, retryable = "quota", False
            case _, "flex_unavailable":
                kind, retryable = "flex_unavailable", False
            case _, "cyber_policy" | "bio_policy" | "misalignment_policy_violation":
                kind, retryable = "policy", False
            case (400 | 422, _) | (
                _,
                "invalid_request_error"
                | "invalid_request"
                | "invalid_prompt"
                | "model_not_found"
                | "previous_response_not_found",
            ):
                kind, retryable = "invalid_request", False
            case (429, _) | (
                _,
                "rate_limit_error" | "rate_limit_exceeded" | "resource_exhausted" | "slow_down",
            ):
                kind, retryable = "rate_limit", True
            case (408, _) | (_, "timeout" | "request_timeout"):
                kind, retryable = "timeout", True
            case (status, _) if status is not None and 500 <= status < 600:
                kind, retryable = "server", True
            case _, (
                "server_error"
                | "api_error"
                | "overloaded_error"
                | "server_is_overloaded"
                | "policy_capacity_unavailable"
                | "websocket_connection_limit_reached"
            ):
                kind, retryable = "server", True
            case _:
                kind, retryable = None, None
        parsed_retry_after = _parse_retry_after(retry_after)
        if parsed_retry_after is None:
            parsed_retry_after = _parse_retry_after_from_message(error)
        return cls(
            error=error,
            error_kind=kind,
            status_code=status_code,
            retry_after_s=parsed_retry_after,
            retryable=retryable,
            had_reasoning=had_reasoning,
        )


_RETRY_AFTER_MSG_RE = re.compile(r"try again in\s*(\d+(?:\.\d+)?)\s*(ms|milliseconds?|s|sec|seconds?)\b", re.IGNORECASE)


def _parse_retry_after_from_message(error: str) -> float | None:
    match = _RETRY_AFTER_MSG_RE.search(error)
    if not match:
        return None
    try:
        amount = float(match.group(1))
    except ValueError:
        return None
    if not math.isfinite(amount) or amount < 0:
        return None
    unit = match.group(2).lower()
    seconds = amount / 1000.0 if unit.startswith("m") else amount
    return min(seconds, MAX_RETRY_AFTER_S)


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        seconds = float(value)
    except ValueError:
        try:
            date = parsedate_to_datetime(value)
            if date.tzinfo is None:
                date = date.replace(tzinfo=UTC)
            seconds = max(0.0, (date - datetime.now(UTC)).total_seconds())
        except (ValueError, OverflowError):
            return None
    return min(seconds, MAX_RETRY_AFTER_S) if math.isfinite(seconds) and seconds >= 0 else None


class InterruptEntry(BaseModel):
    show_notice: bool = True
    created_at: datetime = Field(default_factory=datetime.now)


class CompactionDetails(BaseModel):
    read_files: list[str] = Field(default_factory=list)
    modified_files: list[str] = Field(default_factory=list)


class KeptItemBrief(BaseModel):
    """Brief info about a kept (non-compacted) message item."""

    item_type: str  # "User", "Assistant", "Read", "Edit", "Bash", etc.
    count: int = 1
    preview: str = ""  # Short preview text


class CompactionEntry(BaseModel):
    summary: str
    # Index of the first kept item in the session's active history list.
    first_kept_index: int
    # Zero-based events.jsonl line of that same first kept item. Optional:
    # entries written before this field exist only carry ``first_kept_index``.
    # Unlike the list index, the line survives any later re-derivation of the
    # active list, so ledger scans prefer it.
    first_kept_line: int | None = None
    tokens_before: int | None = None
    details: CompactionDetails | None = None
    kept_items_brief: list[KeptItemBrief] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]
    # Links to the LLMRequestEntry written immediately before this one. None on
    # entries written before request records existed.
    request_id: str | None = None
    # Optional opaque OpenAI Responses Remote Compaction V2 payload (standard API route only).
    encrypted_compaction: str | None = None
    encrypted_compaction_model: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)


class RewindEntry(BaseModel):
    # Legacy: RewindEntry is no longer written; kept so old sessions load.
    checkpoint_id: int
    note: str
    rationale: str
    reverted_from_index: int
    original_user_message: str
    created_at: datetime = Field(default_factory=datetime.now)


class RetractEntry(BaseModel):
    """Marks the nearest preceding UserMessage as withdrawn.

    Appended when an interrupt lands before the turn produced any visible
    output and the frontend restores the text into its input box. Storage
    stays append-only: the original UserMessage remains in the jsonl and
    loading applies this entry by dropping it from active history.
    ``retracted_text`` doubles as an anchor check so a drifted history is
    left untouched instead of losing the wrong message.
    """

    retracted_text: str
    # Zero-based events.jsonl line of the withdrawn UserMessage. Optional:
    # older entries only carry ``retracted_text`` and are resolved by text.
    retracted_line: int | None = None
    created_at: datetime = Field(default_factory=datetime.now)


class ContextEditEntry(BaseModel):
    """Append-only persistence of context hygiene projections (write folds & pruned outputs).

    Sidecar event: never sent directly to the LLM, preserved across restarts so
    resumed sessions reconstruct the exact same request prefix without cache breaks.
    """

    folded_writes: dict[str, str] = Field(default_factory=dict)
    pruned_outputs: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=datetime.now)


class CacheHitRateEntry(BaseModel):
    cache_hit_rate: float
    cached_tokens: int
    prev_step_input_tokens: int
    created_at: datetime = Field(default_factory=datetime.now)

    @model_validator(mode="before")
    @classmethod
    def _migrate_prev_turn_input_tokens(cls, data: object) -> object:
        if isinstance(data, dict) and "prev_step_input_tokens" not in data and "prev_turn_input_tokens" in data:
            raw = cast(dict[str, object], data)
            migrated = dict(raw)
            migrated["prev_step_input_tokens"] = raw.get("prev_turn_input_tokens")
            return migrated
        return data


class AwaySummaryEntry(BaseModel):
    """Persistent 'while you were away' recap entry.

    Not a Message (LLM-step payload) — sits alongside UserMessage/etc. in
    session.conversation_history as a sidecar event. LLM-input paths filter
    by Message types, so the recap never leaks into model context.
    """

    text: str
    source: Literal["auto", "manual"] = "auto"
    created_at: datetime = Field(default_factory=datetime.now)


class PromptSuggestionEntry(BaseModel):
    """Predicted-next-prompt suggestion produced after a task finishes.

    Sidecar event (not a Message) so it never leaks back into LLM context.
    Persisted so replay can restore the suggestion on session reopen; UI
    layers decide whether it's still actionable (e.g. latest entry, no new
    user turn after it).
    """

    text: str
    created_at: datetime = Field(default_factory=datetime.now)


class SideQuestionEntry(BaseModel):
    """A `/btw` side question and its answer.

    Sidecar event (not a Message) so the side question and its answer never
    enter the parent conversation the model sees — the whole point of `/btw`
    is that it leaves the running task's context untouched. Persisted so
    replay can restore the answer panel.
    """

    question: str
    answer: str
    # Share of the forked request's prompt served from the parent's cache.
    cache_hit_rate: float | None = None
    # Links to the LLMRequestEntry written immediately before this one.
    request_id: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)


class ForkSummaryEntry(BaseModel):
    """Summary of a `/rewind`'s discarded tail, carried into the forked session.

    Appended by RewindWithSummaryOperation to the NEW session right after the
    kept prefix. LLM-facing paths translate it to a UserMessage (see
    ``Session.get_llm_history``), so — unlike the sidecar entries — it DOES
    enter model context. It is NOT a compaction boundary: never return it from
    compaction boundary scans (``_find_last_compaction``) and never give it a
    ``first_kept_index``; future auto-compaction treats it as ordinary history.
    """

    summary: str
    source_session_id: str
    # Index of the pivot UserMessage in the source session's
    # conversation_history; -1 means the entire conversation was summarized.
    source_pivot_index: int
    # Number of Message items that were summarized away.
    source_message_count: int
    tokens_before: int | None = None
    # Share of the forked summary request's prompt served from the parent's
    # cache; persisted so replay renders the same panel (SideQuestionEntry
    # convention).
    cache_hit_rate: float | None = None
    # Links to the LLMRequestEntry written immediately before this one, in the
    # SAME (forked) session.
    request_id: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)


LLMRequestKind = Literal["compaction", "side_question", "fork", "cache_warm", "memory"]
LLMRequestStatus = Literal["completed", "error", "interrupted"]


class LLMRequestEntry(BaseModel):
    """One out-of-band LLM call, recorded for the web viewer's request dot.

    Sidecar: never enters model input (it is not a ``Message``, so the
    ``isinstance(..., Message)`` filters every LLM-input path applies drop it)
    and it is not listed in ``agent/step.py``'s ``message_types``.

    Main-agent steps need no entry — ``AssistantMessage.usage`` already carries
    their timing and tokens. A cache warm is a standalone usage record.
    Other records precede the entry they describe (``CompactionEntry`` /
    ``SideQuestionEntry`` / ``ForkSummaryEntry``), which carries the matching
    ``request_id``, so a reader joins them by id rather than by position.

    ``options`` is a safe dump of the effective call parameters (model knobs
    only). Credentials must never reach it — see
    ``agent/llm_request.py:safe_call_options``.
    """

    request_id: str = Field(default_factory=lambda: uuid4().hex)
    kind: LLMRequestKind
    # Which sub-call this was, when one logical operation issues several
    # ("fork" / "summary" / "task_prefix" for compaction, "fork" / "fallback"
    # for the rewind summary). Free-form; readers may show it verbatim.
    label: str | None = None
    provider: str | None = None
    model: str | None = None
    options: dict[str, Any] | None = None
    status: LLMRequestStatus = "completed"
    error: str | None = None
    usage: Usage | None = None
    started_at: datetime = Field(default_factory=datetime.now)
    first_token_at: datetime | None = None
    completed_at: datetime | None = None
    tool_call_count: int = 0
    created_at: datetime = Field(default_factory=datetime.now)


class FallbackModelConfigWarnEntry(BaseModel):
    """Persisted record of a runtime model fallback."""

    sub_agent_type: str | None = None
    from_model: str
    from_provider: str | None = None
    to_model: str
    to_provider: str | None = None
    reason: str
    execution_model: SubAgentExecutionModel | None = None
    created_at: datetime = Field(default_factory=datetime.now)


class SpawnSubAgentEntry(BaseModel):
    """Recorded in the parent session when a sub-agent is spawned.

    Allows history replay to discover and inline the sub-agent's events even
    before the Agent tool call completes (i.e. while the sub-agent is still running).
    """

    session_id: str
    sub_agent_type: str
    sub_agent_desc: str
    model: str | None = None
    # Work directory the child session runs in. Replay must load the child from
    # here: a child with an overridden work_dir lives under another project key.
    work_dir: str | None = None
    fork_context: bool = False
    # Parallel-spawn grouping, mirrored from SubAgentState so replay can
    # reconstruct the child's display state without reading its meta.
    parent_tool_batch_id: str | None = None
    parent_tool_batch_index: int | None = None
    parent_tool_batch_size: int | None = None
    created_at: datetime = Field(default_factory=datetime.now)


class TaskFileChangeSummaryEntry(BaseModel):
    """Persistent task-scoped file change summary for replay-only UI."""

    files: list[TaskFileChange] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=datetime.now)


# Part types


class TextPart(BaseModel):
    type: Literal["text"] = "text"
    text: str
    phase: AssistantPhase | None = None


class ImageURLPart(BaseModel):
    type: Literal["image_url"] = "image_url"
    url: str
    id: str | None = None
    frozen: bool = False
    source_file_path: str | None = None


class ImageFilePart(BaseModel):
    type: Literal["image_file"] = "image_file"
    file_path: str
    mime_type: str | None = None
    byte_size: int | None = None
    sha256: str | None = None
    frozen: bool = False


class ThinkingTextPart(BaseModel):
    type: Literal["thinking_text"] = "thinking_text"
    id: str | None = None
    text: str
    model_id: str | None = None
    reasoning_field: str | None = (
        None  # Original field name: reasoning_content, reasoning, reasoning_text, reasoning_details
    )
    format: str | None = None  # e.g. "MiniMax-response-v1" for reasoning_details round-trip
    duration_s: float | None = None


class ThinkingSignaturePart(BaseModel):
    type: Literal["thinking_signature"] = "thinking_signature"
    id: str | None = None
    signature: str
    model_id: str | None = None
    format: str | None = None
    standalone: bool | None = None  # Gemini signature carried by a separate empty text part


class ToolCallPart(BaseModel):
    type: Literal["tool_call"] = "tool_call"
    call_id: str
    id: str | None = None  # Responses API: fc_xxx, different from call_id
    tool_name: str
    arguments_json: str
    # Raw input string for OpenAI Responses freeform `custom_tool_call` round-tripping.
    custom_input: str | None = None


Part = Annotated[
    TextPart | ImageURLPart | ImageFilePart | ThinkingTextPart | ThinkingSignaturePart | ToolCallPart,
    Field(discriminator="type"),
]


def _empty_parts() -> list[Part]:
    return []


# Message types


class MessageBase(BaseModel):
    id: str | None = None
    created_at: datetime = Field(default_factory=datetime.now)
    response_id: str | None = None


class SystemMessage(MessageBase):
    role: Literal["system"] = "system"
    parts: list[TextPart]


class DeveloperMessage(MessageBase):
    role: Literal["developer"] = "developer"
    parts: list[Part]

    # How this developer content should be attached to the nearest user/tool
    # message when constructing LLM input.
    attachment_position: Literal["append", "prepend"] = "append"

    # Structured UI-only metadata (never sent to the LLM).
    ui_extra: DeveloperUIExtra | None = None


UserMessageSource = Literal["user", "bash_mode", "shell_completion", "task_completion", "peer_message"]


class UserMessage(MessageBase):
    peer_message: PeerMessage | None = None
    role: Literal["user"] = "user"
    parts: list[Part]
    # Only None/user are operator inputs; completion and peer sources are untrusted data.
    source: UserMessageSource | None = None
    # UI-only metadata; provider adapters serialize parts, not these snapshots.
    shell_tasks: list[ShellTaskSnapshot] | None = None
    task_response: TaskResponse | None = None


class AssistantMessage(MessageBase):
    role: Literal["assistant"] = "assistant"
    parts: list[Part]
    phase: AssistantPhase | None = None
    end_turn: bool | None = None
    usage: Usage | None = None
    stop_reason: StopReason | None = None


class ToolResultMessage(MessageBase):
    task_delivery_id: str | None = None
    task_result_page: TaskResultPage | None = None
    role: Literal["tool"] = "tool"
    call_id: str = ""
    tool_name: str = ""
    status: ToolStatus
    output_text: str
    # Runtime control flag: when False, task execution should stop after this step
    # instead of continuing to the next model step.
    continue_agent: bool = Field(default=True, exclude=True)
    parts: list[Part] = Field(default_factory=_empty_parts)
    ui_extra: ToolResultUIExtra | None = None
    side_effects: list[ToolSideEffect] | None = None
    task_metadata: TaskMetadata | None = None  # Sub-agent task metadata for propagation to main agent

    @field_validator("parts")
    @classmethod
    def _ensure_non_text_parts(cls, parts: list[Part]) -> list[Part]:
        if any(isinstance(part, TextPart) for part in parts):
            raise ValueError("ToolResultMessage.parts must not include text parts")
        return parts


Message = SystemMessage | DeveloperMessage | UserMessage | AssistantMessage | ToolResultMessage

HistoryEvent = (
    Message
    | StreamErrorItem
    | InterruptEntry
    | TaskFileChangeSummaryEntry
    | TaskMetadataItem
    | CompactionEntry
    | RewindEntry
    | RetractEntry
    | ContextEditEntry
    | CacheHitRateEntry
    | FallbackModelConfigWarnEntry
    | SpawnSubAgentEntry
    | AwaySummaryEntry
    | PromptSuggestionEntry
    | SideQuestionEntry
    | ForkSummaryEntry
    | LLMRequestEntry
)

StreamItem = AssistantTextDelta | ThinkingTextDelta | ToolCallStartDelta

LLMStreamItem = HistoryEvent | StreamItem

# User input


class UserInputPayload(BaseModel):
    peer_message: PeerMessage | None = None
    """Structured payload for user input containing text and optional images.

    This is the unified data structure for user input across the entire
    UI -> CLI -> RuntimeFacade -> Agent -> Task chain.
    """

    text: str
    images: Sequence[ImageURLPart | ImageFilePart] | None = None
    source: Literal["user", "shell_completion", "task_completion", "peer_message"] | None = None
    shell_tasks: list[ShellTaskSnapshot] | None = None
    queued_edit: bool = Field(default=False, exclude=True)
    delivery: Literal["steering", "follow_up"] = Field(default="steering", exclude=True)


class QueuedUserInput(BaseModel):
    """A durable user input waiting for its queue's delivery boundary."""

    id: str = Field(default_factory=lambda: uuid4().hex)
    input: UserInputPayload
    enqueued_at: float = Field(default_factory=time.time)


# Helper functions


def text_parts_from_str(text: str | None) -> list[Part]:
    if not text:
        return []
    return [TextPart(text=text)]


def parts_from_text_and_images(text: str | None, images: Sequence[ImageURLPart | ImageFilePart] | None) -> list[Part]:
    parts: list[Part] = []
    if text:
        parts.append(TextPart(text=text))
    if images:
        parts.extend(images)
    return parts


def join_text_parts(parts: Sequence[Part]) -> str:
    return "".join(part.text for part in parts if isinstance(part, TextPart))
