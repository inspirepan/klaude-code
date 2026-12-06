from __future__ import annotations

import asyncio
import contextlib
import json
import re
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import cast

from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.attachments.state import reset_attachment_loaded_flags
from klaude_code.agent.cache_safe import (
    build_fork_cache_event,
    build_fork_call_param,
    is_cache_sharable,
)
from klaude_code.agent.context_hygiene import ContextHygieneState, is_dead_length_turn, project_context_history
from klaude_code.agent.llm_request import LLMRequestLog, append_request_records, request_auxiliary_text
from klaude_code.agent.token_estimate import MESSAGE_OVERHEAD_TOKENS, estimate_text_tokens
from klaude_code.const import (
    DEFAULT_ANTHROPIC_THINKING_BUDGET_TOKENS,
    DEFAULT_MAX_TOKENS,
)
from klaude_code.llm import LLMClientABC
from klaude_code.log import DebugType, log_debug
from klaude_code.prompts.compaction import (
    COMPACT_FORK_PROMPT,
    COMPACT_FORK_UPDATE_PROMPT,
    COMPACTION_CONTINUATION_INSTRUCTION,
    COMPACTION_SUMMARY_PREFIX,
    FORK_SUMMARY_USER_PREFIX,
    SUMMARIZATION_PROMPT,
    SUMMARIZATION_SYSTEM_PROMPT,
    TASK_PREFIX_SUMMARIZATION_PROMPT,
    UPDATE_SUMMARIZATION_PROMPT,
)
from klaude_code.protocol import events, llm_param, message
from klaude_code.protocol.models import DiffUIExtra, MarkdownDocUIExtra, MultiUIExtra, Usage
from klaude_code.session.ledger import is_auto_user_message
from klaude_code.session.session import Session

_MAX_TOOL_OUTPUT_CHARS = 4000
_MAX_TOOL_CALL_CHARS = 2000
_DEFAULT_IMAGE_TOKENS = 1200
_DEFAULT_SUMMARIZER_CONTEXT_LIMIT = 32_768
_HIGH_REASONING_EFFORTS = {"high", "xhigh", "max"}
_OVERFLOW_SHRINK_STEPS: tuple[float, ...] = (0.85, 0.70, 0.50, 0.35)
_PRECOMPACT_TRIGGER_RATIO = 0.85
_PRESERVED_USER_MESSAGES_MAX_TOKENS = 4_000
_TEMPLATE_HEADING_RE = re.compile(r"(?m)^##\s+\S")
_MISSING_TEMPLATE_NUDGE = (
    "Reformat your summary using clear Markdown `## ` section headings "
    "(e.g. `## Goal`, `## Constraints & Preferences`, `## Progress`, `## Next Steps`). "
    "Preserve all concrete facts, file paths, and decisions."
)
_IMAGE_DATA_URL_RE = re.compile(r"data:image/[^\s,\"'<>]*;base64,[a-z0-9+/=_%-]*", re.IGNORECASE)
_SYSTEM_REMINDER_RE = re.compile(r"<system-reminder>.*?</system-reminder>", re.DOTALL)
_CONSTRAINTS_SECTION_RE = re.compile(r"(?ms)^(## Constraints & Preferences\s*\n)(.*?)(?=^## |\Z)")
_SUMMARY_INSTRUCTION_LEAK_MARKERS = (
    "不要继续当前任务",
    "不要继续对话",
    "只输出结构化上下文摘要",
    "只输出结构化摘要",
    "只输出更新后的结构化摘要",
    "do not continue the task",
    "do not continue the conversation",
    "only output the structured summary",
    "only output the updated structured summary",
    "tool/continuation/output-format rules",
)
_SUMMARY_TOOL_LEAK_MARKERS = ("不要调用任何工具", "不要使用工具", "do not call any tools")
_SUMMARY_CONTEXT_MARKERS = ("摘要", "summary", "structured", "only output", "只输出")


class CompactionReason(str, Enum):
    THRESHOLD = "threshold"
    OVERFLOW = "overflow"
    MANUAL = "manual"


class _TruncatedSummaryError(RuntimeError):
    pass


@dataclass(frozen=True)
class CompactionConfig:
    reserve_tokens: int
    keep_recent_tokens: int
    max_summary_tokens: int


@dataclass(frozen=True)
class CompactionResult:
    summary: str
    first_kept_index: int
    tokens_before: int | None
    details: message.CompactionDetails | None
    kept_items_brief: list[message.KeptItemBrief]
    fork_event: events.ForkCacheHitRateEvent | None = None
    """Emitted by caller when present; reports cache reuse vs fallback for this compaction."""
    usage: Usage | None = None
    """Usage of the summarizing call (the fork call, or the history summary)."""
    request_id: str | None = None
    """Id of the LLMRequestEntry for that same call; goes onto the entry."""

    def to_entry(self, *, first_kept_line: int | None = None) -> message.CompactionEntry:
        """Convert to a CompactionEntry for persisting in session history.

        ``first_kept_line`` is the events.jsonl line of the first kept item
        (``session.line_index_of(first_kept_index)``): a coordinate that stays
        valid however the active list is later re-derived.
        """
        return message.CompactionEntry(
            summary=self.summary,
            first_kept_index=self.first_kept_index,
            first_kept_line=first_kept_line,
            tokens_before=self.tokens_before,
            details=self.details,
            kept_items_brief=self.kept_items_brief,
            request_id=self.request_id,
        )


# Windows larger than this reserve half of the effective window and compact
# around half full; smaller windows reserve a quarter and compact around
# three quarters full.
_LARGE_CONTEXT_WINDOW_TOKENS = 512 * 1024
_LARGE_WINDOW_RESERVE_RATIO = 0.5
_SMALL_WINDOW_RESERVE_RATIO = 0.25


def autocompact_reserve_tokens(*, context_limit: int, max_tokens: int | None) -> int:
    """Tokens held back below the usable window before threshold compaction fires.

    The ratio applies to the effective window (context limit minus the output
    budget), the same basis ``should_compact_threshold`` triggers on.
    """
    if context_limit <= 0:
        return 0
    effective_window = context_limit - (max_tokens or DEFAULT_MAX_TOKENS)
    if effective_window <= 0:
        effective_window = context_limit
    ratio = _LARGE_WINDOW_RESERVE_RATIO if context_limit > _LARGE_CONTEXT_WINDOW_TOKENS else _SMALL_WINDOW_RESERVE_RATIO
    return int(effective_window * ratio)


def _resolve_compaction_config(
    llm_config: llm_param.LLMConfigParameter,
    *,
    reason: CompactionReason = CompactionReason.THRESHOLD,
) -> CompactionConfig:
    default_reserve = 16384
    default_keep = 20000
    context_limit = llm_config.context_limit or 0
    if context_limit <= 0:
        reserve = default_reserve
        keep_recent = default_keep
    else:
        reserve = autocompact_reserve_tokens(context_limit=context_limit, max_tokens=llm_config.max_tokens)
        keep_recent = min(default_keep, max(4096, int(context_limit * 0.35)))
        max_keep = max(0, context_limit - reserve)
        if max_keep:
            keep_recent = min(keep_recent, max_keep)
    # Manual /compact expresses user intent to aggressively free context, not
    # just bring the session back under the auto threshold. Shrink keep_recent
    # so roughly the last step or two stays uncompacted. Guarded by min() so
    # tiny sessions (where threshold keep is already small) don't inflate back.
    if reason == CompactionReason.MANUAL:
        keep_recent = min(keep_recent, max(2048, min(8192, keep_recent // 4)))
    # Summary budget stays capped at the legacy reserve scale; the reserve
    # itself now scales to a large fraction of the window.
    max_summary = max(1024, int(min(reserve, default_reserve) * 0.8))
    return CompactionConfig(reserve_tokens=reserve, keep_recent_tokens=keep_recent, max_summary_tokens=max_summary)


_OVERFLOW_PATTERNS = [
    re.compile(r"prompt is too long", re.IGNORECASE),
    re.compile(r"exceeds the context window", re.IGNORECASE),
    re.compile(r"input token count.*exceeds the maximum", re.IGNORECASE),
    re.compile(r"maximum prompt length is \d+", re.IGNORECASE),
    re.compile(r"reduce the length of the messages", re.IGNORECASE),
    re.compile(r"maximum context length is \d+ tokens", re.IGNORECASE),
    re.compile(r"exceeds the limit of \d+", re.IGNORECASE),
    re.compile(r"exceeds the available context size", re.IGNORECASE),
    re.compile(r"greater than the context length", re.IGNORECASE),
    re.compile(r"context length exceeded", re.IGNORECASE),
    re.compile(r"\bcontext_length_exceeded\b", re.IGNORECASE),
    re.compile(r"input length.*exceeds.*context", re.IGNORECASE),
    re.compile(r"request (?:body|entity|payload) too large", re.IGNORECASE),
    re.compile(r"input is too long", re.IGNORECASE),
    re.compile(r"too many tokens", re.IGNORECASE),
    re.compile(r"token limit exceeded", re.IGNORECASE),
]

_STATUS_CODE_PATTERN = re.compile(r"^4(00|13|29)\s*(status code)?\s*\(no body\)", re.IGNORECASE)


def is_context_overflow(error_message: str | None) -> bool:
    if not error_message:
        return False
    if _STATUS_CODE_PATTERN.search(error_message):
        return True
    return any(pattern.search(error_message) for pattern in _OVERFLOW_PATTERNS)


def should_compact_threshold(
    *,
    llm_config: llm_param.LLMConfigParameter,
    estimated_input_tokens: int,
    config: CompactionConfig | None = None,
) -> bool:
    compaction_config = config or _resolve_compaction_config(llm_config)
    context_limit = llm_config.context_limit
    if context_limit is None:
        return False

    max_tokens = llm_config.max_tokens if llm_config.max_tokens is not None else DEFAULT_MAX_TOKENS
    effective_context_limit = context_limit - max_tokens
    if effective_context_limit <= 0:
        return False

    return estimated_input_tokens >= effective_context_limit - compaction_config.reserve_tokens


async def run_compaction(
    *,
    session: Session,
    reason: CompactionReason,
    focus: str | None,
    llm_client: LLMClientABC,
    cancel: asyncio.Event | None = None,
    main_profile: AgentProfile | None = None,
    request_log: LLMRequestLog | None = None,
    hygiene_state: ContextHygieneState | None = None,
) -> CompactionResult:
    """Summarize the head of the session into a CompactionEntry.

    ``request_log`` is owned by the caller so the records of the LLM calls made
    here survive a failure (and a model-fallback retry, which calls this again
    with the same log).
    """
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError
    log = request_log if request_log is not None else LLMRequestLog()
    first_request_index = len(log.entries)

    actual_model = llm_client.get_llm_config()
    main_model = main_profile.llm_client.get_llm_config() if main_profile is not None else actual_model
    cut_config = _resolve_compaction_config(
        actual_model if reason == CompactionReason.MANUAL else main_model,
        reason=reason,
    )
    summary_config = _resolve_compaction_config(main_model, reason=reason)
    history = session.conversation_history
    if not history:
        raise ValueError("No conversation history to compact")
    last_compaction_index, last_compaction = _find_last_compaction(history)
    base_start_index = session.compaction_start_index(last_compaction) if last_compaction else 0

    cut_index = _find_cut_index(history, base_start_index, cut_config.keep_recent_tokens)
    cut_index = _adjust_cut_index(history, cut_index, base_start_index)

    if cut_index <= base_start_index:
        raise ValueError("Nothing to compact (session too small)")

    previous_summary = (
        sanitize_summary_instruction_leaks(_strip_trailing_continuation_instruction(last_compaction.summary))
        if last_compaction
        else None
    )
    tokens_before = get_last_context_tokens(session)
    if tokens_before is None:
        tokens_before = estimate_history_tokens(history)

    max_summary_tokens = _compaction_max_tokens(summary_config.max_summary_tokens, actual_model)
    can_use_fork = (
        main_profile is not None
        and last_compaction_index < cut_index
        and is_cache_sharable(main_profile, llm_client)
        and fixed_thinking_budget(actual_model) < max_summary_tokens
    )

    fork_summary: str | None = None
    fork_usage = None
    if can_use_fork:
        assert main_profile is not None
        try:
            fork_summary, fork_usage = await _build_summary_fork(
                session=session,
                cut_index=cut_index,
                llm_client=llm_client,
                main_profile=main_profile,
                focus=focus,
                has_previous_summary=previous_summary is not None,
                max_summary_tokens=max_summary_tokens,
                cancel=cancel,
                request_log=log,
                hygiene_state=hygiene_state,
            )
        except Exception as exc:
            if not isinstance(exc, _TruncatedSummaryError) and not is_context_overflow(str(exc)):
                raise

    if fork_summary is not None:
        # Fork path doesn't split tasks: the LLM sees the real messages up to
        # cut_index, and ``messages_to_summarize`` is still needed by
        # ``collect_file_operations`` below.
        messages_to_summarize = collect_messages(history, base_start_index, cut_index)
        task_prefix_messages: list[message.Message] = []
        summary = fork_summary
    else:
        split_task = _is_split_task(history, base_start_index, cut_index)
        task_start_index = _find_task_start_index(history, base_start_index, cut_index) if split_task else -1

        messages_to_summarize = collect_messages(
            history, base_start_index, task_start_index if split_task else cut_index
        )
        task_prefix_messages = []
        if split_task and task_start_index >= 0:
            task_prefix_messages = collect_messages(history, task_start_index, cut_index)

        if not messages_to_summarize and not task_prefix_messages and not previous_summary:
            raise ValueError("Nothing to compact (no messages to summarize)")

        if cancel is not None and cancel.is_set():
            raise asyncio.CancelledError

        summary = await _build_summary(
            messages_to_summarize=messages_to_summarize,
            task_prefix_messages=task_prefix_messages,
            previous_summary=previous_summary,
            focus=focus,
            llm_client=llm_client,
            max_tokens=max_summary_tokens,
            cancel=cancel,
            session_id=session.id,
            request_log=log,
        )

    summary = sanitize_summary_instruction_leaks(summary)

    preserved_user_block = _format_preserved_user_messages(
        [*messages_to_summarize, *task_prefix_messages],
        max_tokens=_PRESERVED_USER_MESSAGES_MAX_TOKENS,
    )
    if preserved_user_block:
        summary = f"{summary.rstrip()}\n\n{preserved_user_block}"

    file_ops = collect_file_operations(
        session=session,
        summarized_messages=messages_to_summarize,
        task_prefix_messages=task_prefix_messages,
        previous_details=last_compaction.details if last_compaction else None,
    )
    summary += format_file_operations(file_ops.read_files, file_ops.modified_files)
    summary = append_continuation_instruction(summary)

    kept_items_brief = collect_kept_items_brief(history, cut_index)

    fork_event = build_fork_cache_event(
        session_id=session.id,
        fork_label="compact",
        usage=fork_usage,
        fallback_used=fork_summary is None,
    )

    # The fork path makes one call; the fallback path may make two (history
    # summary plus task prefix). The entry links to the primary one.
    if fork_summary is not None:
        primary = log.find("fork", since=first_request_index, status="completed")
    else:
        primary = log.find("summary", since=first_request_index, status="completed") or log.find(
            "task_prefix", since=first_request_index, status="completed"
        )
    return CompactionResult(
        summary=summary,
        first_kept_index=cut_index,
        tokens_before=tokens_before,
        details=file_ops,
        kept_items_brief=kept_items_brief,
        fork_event=fork_event,
        usage=fork_usage if fork_usage is not None else (primary.usage if primary is not None else None),
        request_id=primary.request_id if primary is not None else None,
    )


async def _build_summary_fork(
    *,
    session: Session,
    cut_index: int,
    llm_client: LLMClientABC,
    main_profile: AgentProfile,
    focus: str | None,
    has_previous_summary: bool,
    max_summary_tokens: int,
    cancel: asyncio.Event | None,
    request_log: LLMRequestLog | None = None,
    hygiene_state: ContextHygieneState | None = None,
) -> tuple[str, Usage | None]:
    """Build a summary by asking the main LLM to stop and summarize in-line.

    Only messages before ``cut_index`` are sent; the kept tail is excluded so
    the summary scope aligns with the fallback path. The wire prefix up to
    ``cut_index`` still matches what the parent request sent, so the
    provider prompt cache is reused up to that point.
    """
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError

    prefix_messages = project_context_history(session.get_llm_history(until_index=cut_index), state=hygiene_state)
    base_prompt = COMPACT_FORK_UPDATE_PROMPT if has_previous_summary else COMPACT_FORK_PROMPT
    prompt_text = f"{base_prompt}\n\nAdditional focus: {focus}" if focus else base_prompt

    call_param = build_fork_call_param(
        session=session,
        main_profile=main_profile,
        prefix_messages=prefix_messages,
        extra=[message.UserMessage(parts=[message.TextPart(text=prompt_text)])],
        max_tokens=max_summary_tokens,
    )

    return await _request_summary(
        call_param,
        llm_client,
        cancel,
        request_log,
        label="fork",
        allow_template_nudge=True,
    )


def collect_kept_items_brief(history: list[message.HistoryEvent], cut_index: int) -> list[message.KeptItemBrief]:
    """Extract brief info about kept (non-compacted) messages."""
    items: list[message.KeptItemBrief] = []
    tool_counts: dict[str, int] = {}

    def _flush_tool_counts() -> None:
        for tool_name, count in tool_counts.items():
            items.append(message.KeptItemBrief(item_type=tool_name, count=count))
        tool_counts.clear()

    def _get_preview(text: str, max_len: int = 30) -> str:
        text = text.strip().replace("\n", " ")
        if len(text) > max_len:
            return text[:max_len] + "..."
        return text

    for idx in range(cut_index, len(history)):
        item = history[idx]
        if isinstance(item, message.CompactionEntry):
            continue

        if isinstance(item, message.UserMessage):
            _flush_tool_counts()
            text = _join_text_parts(item.parts)
            items.append(message.KeptItemBrief(item_type="User", preview=_get_preview(text)))

        elif isinstance(item, message.AssistantMessage):
            _flush_tool_counts()
            text = _join_text_parts(item.parts)
            if text.strip():
                items.append(message.KeptItemBrief(item_type="Assistant", preview=_get_preview(text)))

        elif isinstance(item, message.ToolResultMessage):
            tool_name = _normalize_tool_name(str(item.tool_name))
            tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1

    _flush_tool_counts()
    return items


def _normalize_tool_name(tool_name: str) -> str:
    """Return tool name as-is (no normalization).

    We intentionally avoid enumerating tool names here; display should reflect
    what was recorded in history.
    """

    return tool_name.strip()


def _call_args_probably_modify_file(args: dict[str, object]) -> bool:
    """Heuristically detect file modifications from tool call arguments.

    This avoids enumerating tool names; we infer intent from argument structure.
    """

    # Common edit signature.
    if "old" in args and "new" in args:
        return True
    # Common write signature.
    if "content" in args:
        return True
    # Common apply_patch signature.
    patch = args.get("patch")
    if isinstance(patch, str) and "*** Begin Patch" in patch:
        return True
    # Batch edits.
    edits = args.get("edits")
    return isinstance(edits, list)


_SYNTHETIC_USER_EXACT_PREFIXES = (
    "The previous response reached its output token limit. Continue from where it stopped",
    "<summary>",
    "The conversation history before this point was compacted",
)


def _extract_preserved_user_messages(
    messages: Sequence[message.Message],
    *,
    max_tokens: int = _PRESERVED_USER_MESSAGES_MAX_TOKENS,
) -> list[str]:
    """Keep recent real operator messages verbatim (reverse chronological) within token budget."""
    kept: list[str] = []
    used = 0
    for msg in reversed(messages):
        if not isinstance(msg, message.UserMessage) or msg.source not in {None, "user"}:
            continue
        if is_auto_user_message(msg):
            continue
        text = _strip_system_reminders(_join_text_parts(msg.parts)).strip()
        if not text or text.startswith(_SYNTHETIC_USER_EXACT_PREFIXES):
            continue
        tokens = estimate_text_tokens(text) + 4
        if kept and used + tokens > max_tokens:
            break
        if tokens > max_tokens:
            text = _trim_summary_text(text, max_tokens - 4)
            if not text:
                continue
            tokens = estimate_text_tokens(text) + 4
        kept.append(text)
        used += tokens
    kept.reverse()
    return kept


def _format_preserved_user_messages(
    messages: Sequence[message.Message],
    *,
    max_tokens: int = _PRESERVED_USER_MESSAGES_MAX_TOKENS,
) -> str:
    kept = _extract_preserved_user_messages(messages, max_tokens=max_tokens)
    if not kept:
        return ""
    body = "\n\n".join(f"- {item}" for item in kept)
    return f"<user-messages>\n{body}\n</user-messages>"


def should_precompact_threshold(
    *,
    current_tokens: int,
    context_limit: int | None,
    max_tokens: int | None = None,
) -> bool:
    """Return True when context is in the 85%-100% warm-cache pre-compaction window."""
    if context_limit is None or context_limit <= 0 or current_tokens <= 0:
        return False
    effective_window = context_limit - (max_tokens or DEFAULT_MAX_TOKENS)
    if effective_window <= 0:
        effective_window = context_limit
    reserve = autocompact_reserve_tokens(context_limit=context_limit, max_tokens=max_tokens)
    threshold = effective_window - reserve
    if threshold <= 0:
        return False
    return int(threshold * _PRECOMPACT_TRIGGER_RATIO) <= current_tokens < threshold


def _latest_compaction_entry_id(history: Sequence[message.HistoryEvent]) -> int | None:
    for item in reversed(history):
        if isinstance(item, message.CompactionEntry):
            return id(item)
    return None


class SpeculativeCompactionSlot:
    """Runs one background pre-compaction while KV cache is still warm and adopts it on threshold."""

    def __init__(self) -> None:
        self._task: asyncio.Task[tuple[CompactionResult, LLMRequestLog]] | None = None
        self._cancel: asyncio.Event | None = None
        self._model_name: str | None = None
        self._started_history_len: int = 0
        self._prefix_tail_id: int | None = None
        self._latest_compaction_id: int | None = None

    def cancel(self) -> None:
        if self._cancel is not None:
            self._cancel.set()
        task = self._task
        self._task = None
        self._cancel = None
        self._model_name = None
        self._started_history_len = 0
        self._prefix_tail_id = None
        self._latest_compaction_id = None
        if task is not None:
            if not task.done():
                task.cancel()
            elif not task.cancelled():
                with contextlib.suppress(Exception):
                    _ = task.exception()

    def maybe_start(
        self,
        *,
        session: Session,
        llm_client: LLMClientABC,
        main_profile: AgentProfile,
        hygiene_state: ContextHygieneState | None = None,
    ) -> bool:
        if self._task is not None:
            return False
        if not session.conversation_history:
            return False
        cancel = asyncio.Event()
        self._cancel = cancel
        self._model_name = main_profile.llm_client.model_name
        self._started_history_len = len(session.conversation_history)
        self._prefix_tail_id = id(session.conversation_history[-1])
        self._latest_compaction_id = _latest_compaction_entry_id(session.conversation_history)

        async def _worker() -> tuple[CompactionResult, LLMRequestLog]:
            request_log = LLMRequestLog()
            result = await run_compaction(
                session=session,
                reason=CompactionReason.THRESHOLD,
                focus=None,
                llm_client=llm_client,
                cancel=cancel,
                main_profile=main_profile,
                hygiene_state=hygiene_state,
                request_log=request_log,
            )
            return result, request_log

        task = asyncio.create_task(_worker())
        self._task = task

        def _on_done(done_task: asyncio.Task[tuple[CompactionResult, LLMRequestLog]]) -> None:
            if done_task.cancelled():
                if self._task is done_task:
                    self.cancel()
                return
            exc = done_task.exception()
            if exc is not None and self._task is done_task:
                self.cancel()

        task.add_done_callback(_on_done)
        return True

    def take_if_ready(self, *, session: Session, model_name: str) -> tuple[CompactionResult, LLMRequestLog] | None:
        task = self._task
        if task is None or not task.done():
            return None
        expected_model = self._model_name
        started_len = self._started_history_len
        prefix_tail_id = self._prefix_tail_id
        expected_compaction_id = self._latest_compaction_id
        self.cancel()
        if task.cancelled() or task.exception() is not None:
            return None
        if expected_model != model_name:
            return None
        history = session.conversation_history
        if len(history) < started_len or started_len <= 0 or id(history[started_len - 1]) != prefix_tail_id:
            return None
        if _latest_compaction_entry_id(history) != expected_compaction_id:
            return None
        result, request_log = task.result()
        if result.first_kept_index >= len(history):
            return None
        return result, request_log


def collect_file_operations(
    *,
    session: Session,
    summarized_messages: list[message.Message],
    task_prefix_messages: list[message.Message],
    previous_details: message.CompactionDetails | None,
) -> message.CompactionDetails:
    read_set: set[str] = set()
    modified_set: set[str] = set()

    if previous_details is not None:
        read_set.update(previous_details.read_files)
        modified_set.update(previous_details.modified_files)

    for path in session.file_tracker:
        read_set.add(path)

    for msg in (*summarized_messages, *task_prefix_messages):
        if isinstance(msg, message.AssistantMessage):
            _extract_file_ops_from_tool_calls(msg, read_set, modified_set)
        if isinstance(msg, message.ToolResultMessage):
            _extract_modified_files_from_tool_result(msg, modified_set)

    read_files = sorted(read_set - modified_set)
    modified_files = sorted(modified_set)
    return message.CompactionDetails(read_files=read_files, modified_files=modified_files)


def _extract_file_ops_from_tool_calls(
    msg: message.AssistantMessage, read_set: set[str], modified_set: set[str]
) -> None:
    for part in msg.parts:
        if not isinstance(part, message.ToolCallPart):
            continue
        try:
            args = json.loads(part.arguments_json)
        except json.JSONDecodeError:
            continue
        if not isinstance(args, dict):
            continue
        args_dict = cast(dict[str, object], args)
        path = args_dict.get("file_path") or args_dict.get("path")
        if not isinstance(path, str):
            continue

        # Always track referenced paths as read context.
        read_set.add(path)

        # Detect modifications via argument structure (no tool name enumeration).
        if _call_args_probably_modify_file(args_dict):
            modified_set.add(path)


def _extract_modified_files_from_tool_result(msg: message.ToolResultMessage, modified_set: set[str]) -> None:
    ui_extra = msg.ui_extra
    if ui_extra is None:
        return
    match ui_extra:
        case DiffUIExtra() as diff:
            modified_set.update(file.file_path for file in diff.files)
        case MarkdownDocUIExtra() as doc:
            modified_set.add(doc.file_path)
        case MultiUIExtra() as multi:
            for item in multi.items:
                if isinstance(item, DiffUIExtra):
                    modified_set.update(file.file_path for file in item.files)
                elif isinstance(item, MarkdownDocUIExtra):
                    modified_set.add(item.file_path)
        case _:
            pass


def format_file_operations(read_files: list[str], modified_files: list[str]) -> str:
    sections: list[str] = []
    if read_files:
        sections.append("<read-files>\n" + "\n".join(read_files) + "\n</read-files>")
    if modified_files:
        sections.append("<modified-files>\n" + "\n".join(modified_files) + "\n</modified-files>")
    if not sections:
        return ""
    return "\n\n" + "\n\n".join(sections)


def sanitize_summary_instruction_leaks(summary: str) -> str:
    """Remove compaction meta-instructions leaked into summary constraints."""

    def _replace(match: re.Match[str]) -> str:
        header = match.group(1)
        body = match.group(2)
        kept_lines = [line for line in body.splitlines() if not _is_summary_instruction_leak(line)]
        kept_body = "\n".join(kept_lines).strip()
        if not kept_body:
            kept_body = "- (none)"
        return f"{header}{kept_body}\n\n"

    return _CONSTRAINTS_SECTION_RE.sub(_replace, summary)


def _is_summary_instruction_leak(line: str) -> bool:
    normalized = line.strip().lower()
    if not normalized.startswith(("-", "*")):
        return False
    if any(marker in normalized for marker in _SUMMARY_INSTRUCTION_LEAK_MARKERS):
        return True
    has_tool_marker = any(marker in normalized for marker in _SUMMARY_TOOL_LEAK_MARKERS)
    has_summary_context = any(marker in normalized for marker in _SUMMARY_CONTEXT_MARKERS)
    return has_tool_marker and has_summary_context


def append_continuation_instruction(summary: str) -> str:
    base = _strip_trailing_continuation_instruction(summary).rstrip()
    return f"{base}\n\n{COMPACTION_CONTINUATION_INSTRUCTION}"


def _strip_trailing_continuation_instruction(summary: str) -> str:
    stripped = summary.rstrip()
    if stripped.endswith(COMPACTION_CONTINUATION_INSTRUCTION):
        return stripped[: -len(COMPACTION_CONTINUATION_INSTRUCTION)].rstrip()
    return summary


def _find_last_compaction(
    history: list[message.HistoryEvent],
) -> tuple[int, message.CompactionEntry | None]:
    for idx in range(len(history) - 1, -1, -1):
        item = history[idx]
        if isinstance(item, message.CompactionEntry):
            return idx, item
    return -1, None


def _find_cut_index(history: list[message.HistoryEvent], start_index: int, keep_recent_tokens: int) -> int:
    tokens = 0
    cut_index = start_index
    for idx in range(len(history) - 1, start_index - 1, -1):
        item = history[idx]
        if isinstance(item, message.CompactionEntry):
            continue
        if isinstance(item, (message.Message, message.ForkSummaryEntry)):
            tokens += _estimate_tokens(item)
        # Never cut on a tool result; keeping tool results without their corresponding
        # assistant tool call breaks LLM-facing history.
        if (
            tokens >= keep_recent_tokens
            and isinstance(item, message.Message)
            and not isinstance(item, message.ToolResultMessage)
        ):
            cut_index = idx
            break
    return cut_index


def _adjust_cut_index(history: list[message.HistoryEvent], cut_index: int, start_index: int) -> int:
    if not history:
        return 0
    if cut_index < start_index:
        return start_index

    def _skip_leading_tool_results(idx: int) -> int:
        while idx < len(history) and isinstance(history[idx], message.ToolResultMessage):
            idx += 1
        return idx

    # Prefer moving the cut backwards to include the assistant tool call.
    while cut_index > start_index and isinstance(history[cut_index], message.ToolResultMessage):
        cut_index -= 1

    # If we cannot move backwards enough (e.g. start_index is itself a tool result due to
    # old persisted sessions), move forward to avoid starting kept history with tool results.
    if isinstance(history[cut_index], message.ToolResultMessage):
        forward = _skip_leading_tool_results(cut_index)
        if forward < len(history):
            cut_index = forward

    if isinstance(history[cut_index], message.DeveloperMessage):
        forward = _find_anchor_index(history, cut_index + 1, forward=True)
        if forward is not None:
            cut_index = forward
        else:
            backward = _find_anchor_index(history, cut_index - 1, forward=False)
            if backward is not None:
                cut_index = backward

    # Final safety: never split an Assistant's tool_calls from their ToolResults.
    # If the most recent Assistant in compacted has any tool_call without a matching
    # ToolResult in compacted, move cut back so that Assistant + its results move to
    # kept together. This protects get_llm_history's _strip_dangling_tool_calls from
    # fabricating synthetic "interrupted" messages (which also breaks cache prefix
    # match with the parent request).
    return _avoid_splitting_tool_step(history, cut_index, start_index)


def _avoid_splitting_tool_step(history: list[message.HistoryEvent], cut_index: int, start_index: int) -> int:
    """Walk compacted backwards; if the most recent Assistant has dangling tool_calls,
    move cut_index to before that Assistant.
    """
    if cut_index <= start_index:
        return cut_index

    answered: set[str] = {it.call_id for it in history[:cut_index] if isinstance(it, message.ToolResultMessage)}

    for idx in range(cut_index - 1, start_index - 1, -1):
        item = history[idx]
        if not isinstance(item, message.AssistantMessage):
            continue
        call_ids = [p.call_id for p in item.parts if isinstance(p, message.ToolCallPart)]
        if not call_ids:
            # Pure text Assistant — cut is safe here.
            return cut_index
        if any(cid not in answered for cid in call_ids):
            # Dangling. Exclude this Assistant from compacted.
            return idx
        # All tool_calls for this Assistant are matched in compacted.
        return cut_index
    return cut_index


def _find_anchor_index(history: list[message.HistoryEvent], start: int, *, forward: bool) -> int | None:
    """Find a safe cut-boundary position (UserMessage or AssistantMessage).

    ToolResultMessage is rejected because cut_index landing on a ToolResult leaves
    its paired tool_call stranded in compacted (dangling) and strands the real
    ToolResult at the head of kept where it gets stripped.

    DeveloperMessage is skipped because this search is invoked precisely to escape
    a DeveloperMessage cut position.

    The final ``_avoid_splitting_tool_step`` pass catches the remaining unsafe
    case: cut landing immediately before an Assistant whose tool_calls have
    results in compacted (rare, only via backward anchor).
    """
    indices = range(start, len(history)) if forward else range(start, -1, -1)
    for idx in indices:
        if isinstance(history[idx], (message.UserMessage, message.AssistantMessage)):
            return idx
    return None


def _is_split_task(history: list[message.HistoryEvent], start_index: int, cut_index: int) -> bool:
    if cut_index <= start_index:
        return False
    if isinstance(history[cut_index], message.UserMessage):
        return False
    task_start_index = _find_task_start_index(history, start_index, cut_index)
    return task_start_index >= 0


def _find_task_start_index(history: list[message.HistoryEvent], start_index: int, cut_index: int) -> int:
    for idx in range(cut_index, start_index - 1, -1):
        if isinstance(history[idx], message.UserMessage):
            return idx
    return -1


def collect_messages(history: list[message.HistoryEvent], start_index: int, end_index: int) -> list[message.Message]:
    if end_index < start_index:
        return []
    out: list[message.Message] = []
    for item in history[start_index:end_index]:
        if isinstance(item, message.SystemMessage):
            continue
        if isinstance(item, message.Message):
            out.append(item)
        elif isinstance(item, message.ForkSummaryEntry):
            # A /rewind summary is ordinary LLM-facing history; project it so
            # the non-cache-sharing summary path does not silently drop it.
            out.append(message.UserMessage(parts=[message.TextPart(text=FORK_SUMMARY_USER_PREFIX + item.summary)]))
    return out


async def _build_summary(
    *,
    messages_to_summarize: list[message.Message],
    task_prefix_messages: list[message.Message],
    previous_summary: str | None,
    focus: str | None,
    llm_client: LLMClientABC,
    max_tokens: int,
    cancel: asyncio.Event | None,
    session_id: str,
    request_log: LLMRequestLog | None = None,
) -> str:
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError

    if task_prefix_messages:
        history_work = (
            _generate_summary(
                messages_to_summarize, llm_client, max_tokens, focus, previous_summary, cancel, session_id, request_log
            )
            if messages_to_summarize
            else asyncio.sleep(0, result=previous_summary or "")
        )
        prefix_work = _generate_task_prefix_summary(
            task_prefix_messages, llm_client, max_tokens, cancel, session_id, request_log
        )
        workers = [asyncio.create_task(history_work), asyncio.create_task(prefix_work)]
        try:
            history_summary, task_prefix_summary = await asyncio.gather(*workers)
        finally:
            for worker in workers:
                if not worker.done():
                    worker.cancel()
            await asyncio.gather(*workers, return_exceptions=True)
        return f"{COMPACTION_SUMMARY_PREFIX}\n\n<summary>{history_summary}\n\n---\n\n**Task Context (current task):**\n\n{task_prefix_summary}\n\n</summary>"

    return await _generate_summary(
        messages_to_summarize,
        llm_client,
        max_tokens,
        focus,
        previous_summary,
        cancel,
        session_id,
        request_log,
    )


async def _generate_summary(
    messages_to_summarize: list[message.Message],
    llm_client: LLMClientABC,
    max_tokens: int,
    focus: str | None,
    previous_summary: str | None,
    cancel: asyncio.Event | None,
    session_id: str,
    request_log: LLMRequestLog | None = None,
) -> str:
    base_prompt = UPDATE_SUMMARIZATION_PROMPT if previous_summary else SUMMARIZATION_PROMPT
    instructions = f"<instructions>\n{base_prompt}\n</instructions>"
    if focus:
        instructions += f"\n\nAdditional focus: {focus}"
    return await _call_summarizer(
        messages=messages_to_summarize,
        instructions=instructions,
        previous_summary=previous_summary,
        llm_client=llm_client,
        max_tokens=max_tokens,
        cancel=cancel,
        session_id=session_id,
        request_log=request_log,
        label="summary",
    )


async def _generate_task_prefix_summary(
    messages: list[message.Message],
    llm_client: LLMClientABC,
    max_tokens: int,
    cancel: asyncio.Event | None,
    session_id: str,
    request_log: LLMRequestLog | None = None,
) -> str:
    return await _call_summarizer(
        messages=messages,
        instructions=TASK_PREFIX_SUMMARIZATION_PROMPT,
        previous_summary=None,
        llm_client=llm_client,
        max_tokens=max_tokens,
        cancel=cancel,
        session_id=session_id,
        request_log=request_log,
        label="task_prefix",
    )


async def _call_summarizer(
    *,
    messages: list[message.Message],
    instructions: str,
    previous_summary: str | None,
    llm_client: LLMClientABC,
    max_tokens: int,
    cancel: asyncio.Event | None,
    session_id: str,
    request_log: LLMRequestLog | None = None,
    label: str,
) -> str:
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError
    actual_model = llm_client.get_llm_config()
    scale_factors: tuple[float, ...] = (1.0, *_OVERFLOW_SHRINK_STEPS)
    last_exc: Exception | None = None
    prev_prompt_len: int | None = None
    effective_scale = 1.0
    for idx, scale in enumerate(scale_factors):
        effective_scale = scale if idx == 0 else min(scale, effective_scale * 0.75)
        prompt = _fit_summary_prompt(
            messages,
            instructions,
            previous_summary,
            actual_model.context_limit,
            max_tokens,
            budget_scale=effective_scale,
        )
        # Keep halving transcript budget via _fit_summary_prompt until prompt actually shrinks,
        # preserving summarization instructions, focus, and high-priority user messages.
        while prev_prompt_len is not None and len(prompt) >= prev_prompt_len and effective_scale > 0.05:
            effective_scale *= 0.5
            prompt = _fit_summary_prompt(
                messages,
                instructions,
                previous_summary,
                actual_model.context_limit,
                max_tokens,
                budget_scale=effective_scale,
            )
        if prev_prompt_len is not None and len(prompt) >= prev_prompt_len:
            break
        prev_prompt_len = len(prompt)
        call_param = llm_param.LLMCallParameter(
            input=[message.UserMessage(parts=message.text_parts_from_str(prompt))],
            system=SUMMARIZATION_SYSTEM_PROMPT,
            session_id=session_id,
            max_tokens=max_tokens,
            effort="low" if actual_model.effort in _HIGH_REASONING_EFFORTS else actual_model.effort,
            thinking=_standalone_thinking(actual_model, max_tokens),
        )
        try:
            text, _ = await _request_summary(
                call_param,
                llm_client,
                cancel,
                request_log,
                label=label,
                allow_template_nudge=label in {"summary", "task_prefix"},
            )
            return text
        except Exception as exc:
            if not is_context_overflow(str(exc)):
                raise
            last_exc = exc
    assert last_exc is not None
    raise last_exc


def _compaction_max_tokens(target: int, model: llm_param.LLMConfigParameter) -> int:
    max_tokens = min(target, model.max_tokens or target)
    if model.context_limit:
        max_tokens = min(max_tokens, max(1, model.context_limit // 2))
    return max_tokens


def fixed_thinking_budget(model: llm_param.LLMConfigParameter) -> int:
    """Return the fixed budget counted against max_tokens by Anthropic providers."""
    if (
        model.thinking
        and model.thinking.type == "enabled"
        and model.protocol
        in {
            llm_param.LLMClientProtocol.ANTHROPIC,
            llm_param.LLMClientProtocol.BEDROCK,
        }
    ):
        return model.thinking.budget_tokens or DEFAULT_ANTHROPIC_THINKING_BUDGET_TOKENS
    return 0


def _standalone_thinking(model: llm_param.LLMConfigParameter, max_tokens: int) -> llm_param.Thinking | None:
    thinking = model.thinking
    if thinking is None:
        return None
    if thinking.reasoning_effort in _HIGH_REASONING_EFFORTS:
        thinking = thinking.model_copy(update={"reasoning_effort": "low"})
    if fixed_thinking_budget(model) >= max_tokens:
        if max_tokens // 2 < 1024:
            return thinking.model_copy(update={"type": "disabled", "budget_tokens": None})
        return thinking.model_copy(update={"budget_tokens": max_tokens // 2})
    return thinking


async def _request_summary(
    call_param: llm_param.LLMCallParameter,
    llm_client: LLMClientABC,
    cancel: asyncio.Event | None,
    request_log: LLMRequestLog | None,
    *,
    label: str,
    allow_template_nudge: bool = False,
) -> tuple[str, Usage | None]:
    def validate(final_message: message.AssistantMessage | None, text: str) -> None:
        stop_reason = final_message.stop_reason if final_message is not None else None
        if stop_reason == "length":
            raise _TruncatedSummaryError("Summarizer reached its output token limit")
        if stop_reason != "stop":
            raise RuntimeError(f"Summarizer did not finish successfully (stop reason: {stop_reason})")
        if not text:
            raise ValueError("Summarizer returned empty output")

    log = request_log if request_log is not None else LLMRequestLog()
    output = await request_auxiliary_text(
        call_param,
        llm_client,
        log,
        kind="compaction",
        label=label,
        validate=validate,
        cancel=cancel,
    )
    text = output.text
    usage = output.usage
    if allow_template_nudge and len(text.strip()) >= 200 and not _TEMPLATE_HEADING_RE.search(text):
        nudge_param = call_param.model_copy(
            update={
                "input": [
                    *call_param.input,
                    message.AssistantMessage(parts=[message.TextPart(text=text)]),
                    message.UserMessage(parts=[message.TextPart(text=_MISSING_TEMPLATE_NUDGE)]),
                ]
            }
        )
        try:
            nudged = await request_auxiliary_text(
                nudge_param,
                llm_client,
                log,
                kind="compaction",
                label=f"{label}_nudge",
                validate=validate,
                cancel=cancel,
            )
            if _TEMPLATE_HEADING_RE.search(nudged.text):
                return nudged.text, nudged.usage or usage
        except Exception:
            pass
    return text, usage


@dataclass
class _TranscriptBlock:
    text: str
    priority: int
    compact_text: str | None = None
    recent: bool = False

    @property
    def tokens(self) -> int:
        return estimate_text_tokens(self.text) + 2 if self.text else 0


def _tool_reference(call: message.ToolCallPart) -> str:
    try:
        args = json.loads(call.arguments_json)
    except ValueError:
        return call.tool_name
    if isinstance(args, dict):
        for key in ("file_path", "path", "work_dir", "url"):
            ref = args.get(key)
            if isinstance(ref, str) and ref:
                return f"{call.tool_name} {_truncate_text(_omit_image_data(ref), 240)}"
    return call.tool_name


def _fit_summary_prompt(
    messages: list[message.Message],
    instructions: str,
    previous_summary: str | None,
    context_limit: int | None,
    max_tokens: int,
    *,
    budget_scale: float = 1.0,
) -> str:
    limit = context_limit or _DEFAULT_SUMMARIZER_CONTEXT_LIMIT
    safety_margin = min(2048, max(128, limit // 20))
    instructions = _omit_image_data(instructions)
    fixed_prompt = f"<conversation>\n\n</conversation>\n\n{instructions}"
    budget = (
        limit
        - max_tokens
        - safety_margin
        - estimate_text_tokens(SUMMARIZATION_SYSTEM_PROMPT)
        - estimate_text_tokens(fixed_prompt)
        - 2 * MESSAGE_OVERHEAD_TOKENS
    )
    if budget < 0:
        raise ValueError("Compaction model context window cannot fit the summary instructions")
    if budget_scale < 1.0:
        budget = max(256, int(budget * budget_scale))

    blocks: list[_TranscriptBlock] = []
    calls: dict[str, message.ToolCallPart] = {}
    last_user = max(
        (i for i, msg in enumerate(messages) if isinstance(msg, message.UserMessage) and msg.source in {None, "user"}),
        default=-1,
    )
    for index, msg in enumerate(messages):
        if is_dead_length_turn(msg):
            continue
        recent = index >= len(messages) - 8
        priority = 2 if recent else 1
        compact_text: str | None = None
        if isinstance(msg, message.UserMessage) and msg.source in {None, "user"}:
            priority = 5 if index == last_user else 3
        elif isinstance(msg, message.AssistantMessage):
            tool_calls = [part for part in msg.parts if isinstance(part, message.ToolCallPart)]
            calls.update((call.call_id, call) for call in tool_calls)
            compact_text = _serialize_message(msg, compact=True)
            if recent and any(_tool_reference(call) != call.tool_name for call in tool_calls):
                priority = 3
        elif isinstance(msg, message.ToolResultMessage):
            call = calls.get(msg.call_id)
            ref = _tool_reference(call) if call is not None else msg.tool_name or "Tool result"
            compact_text = f"[{ref} output omitted]"
            priority = 1
        text = _serialize_message(msg, include_image_refs=True)
        if text:
            blocks.append(_TranscriptBlock(text, priority, compact_text, recent))

    checkpoint = _TranscriptBlock(_omit_image_data(previous_summary or ""), priority=4)
    if checkpoint.text:
        budget -= estimate_text_tokens("<previous-summary>\n\n</previous-summary>\n\n")
    _fit_transcript_blocks([*blocks, checkpoint], max(0, budget))
    transcript = "\n\n".join(block.text for block in blocks if block.text)
    prompt = f"<conversation>\n{transcript}\n</conversation>\n\n"
    if checkpoint.text:
        prompt += f"<previous-summary>\n{checkpoint.text}\n</previous-summary>\n\n"
    return prompt + instructions


def _fit_transcript_blocks(blocks: list[_TranscriptBlock], budget: int) -> None:
    remaining = budget - sum(block.tokens for block in blocks)
    # Shrink tool chatter, with the recent batches last, before dropping whole items.
    for block in sorted(blocks, key=lambda block: block.recent):
        if remaining >= 0:
            return
        if block.compact_text is None:
            continue
        tokens = block.tokens
        reduced = estimate_text_tokens(block.compact_text) + 2 if block.compact_text else 0
        if reduced < tokens:
            remaining += tokens - reduced
            block.text = block.compact_text

    for block in sorted(blocks, key=lambda block: block.priority):
        if remaining >= 0:
            return
        tokens = block.tokens
        block.text = _trim_summary_text(block.text, tokens + remaining - 2)
        remaining += tokens - block.tokens


def _trim_summary_text(text: str, budget: int) -> str:
    marker = "\n[... omitted ...]\n"
    if budget <= estimate_text_tokens(marker):
        return ""
    # Keep both ends of the final partially retained item.
    left, right = 0, len(text) - 1
    retained = ""
    while left <= right:
        size = (left + right) // 2
        head = size // 2
        tail = size - head
        candidate = text[:head] + marker + text[len(text) - tail :]
        if estimate_text_tokens(candidate) <= budget:
            retained = candidate
            left = size + 1
        else:
            right = size - 1
    return retained


def serialize_conversation(messages: list[message.Message]) -> str:
    return "\n\n".join(text for msg in messages if (text := _serialize_message(msg)))


def _serialize_message(msg: message.Message, *, compact: bool = False, include_image_refs: bool = False) -> str:
    if isinstance(msg, message.UserMessage):
        text = _strip_system_reminders(_join_text_parts(msg.parts))
        images = _render_images(msg.parts) if not text or include_image_refs else ""
        text = "\n".join(part for part in (text, images) if part)
        return f"[User]: {text}" if text else ""
    if isinstance(msg, message.AssistantMessage):
        text_parts: list[str] = []
        thinking_parts: list[str] = []
        tool_calls: list[str] = []
        for part in msg.parts:
            if isinstance(part, message.TextPart):
                text_parts.append(_omit_image_data(part.text))
            elif isinstance(part, message.ThinkingTextPart) and not compact:
                thinking_parts.append(_omit_image_data(part.text))
            elif isinstance(part, message.ToolCallPart):
                if compact:
                    tool_calls.append(f"[{_tool_reference(part)} input omitted]")
                else:
                    args = _truncate_text(_omit_image_data(part.arguments_json), _MAX_TOOL_CALL_CHARS)
                    tool_calls.append(f"{part.tool_name}({args})")
        blocks: list[str] = []
        if thinking_parts:
            blocks.append("[Assistant thinking]: " + "\n".join(thinking_parts))
        if text_parts:
            blocks.append("[Assistant]: " + "\n".join(text_parts))
        if tool_calls:
            blocks.append("[Assistant tool calls]: " + "; ".join(tool_calls))
        return "\n\n".join(blocks)
    if isinstance(msg, message.ToolResultMessage):
        content = _truncate_text(_omit_image_data(msg.output_text), _MAX_TOOL_OUTPUT_CHARS)
        return f"[Tool result]: {content}" if content else ""
    if isinstance(msg, message.DeveloperMessage):
        text = _strip_system_reminders(_join_text_parts(msg.parts))
        return f"[Developer]: {text}" if text else ""
    text = _join_text_parts(msg.parts)
    return f"[System]: {text}" if text else ""


def _omit_image_data(text: str) -> str:
    return _IMAGE_DATA_URL_RE.sub("[image omitted]", text)


def _strip_system_reminders(text: str) -> str:
    """Remove <system-reminder>...</system-reminder> blocks from text."""
    return _SYSTEM_REMINDER_RE.sub("", text).strip()


def _join_text_parts(parts: Sequence[message.Part]) -> str:
    return _omit_image_data(message.join_text_parts(parts))


def _render_images(parts: Sequence[message.Part]) -> str:
    images: list[str] = []
    for part in parts:
        if isinstance(part, message.ImageURLPart):
            images.append("[image omitted]" if part.url.lower().startswith("data:") else part.url)
        elif isinstance(part, message.ImageFilePart):
            images.append(part.file_path)
    if not images:
        return ""
    return "image: " + ", ".join(images)


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "...(truncated)"


def estimate_history_tokens(history: list[message.HistoryEvent]) -> int:
    # ForkSummaryEntry projects into the LLM-facing view (as a UserMessage),
    # so its text counts toward the context estimate like a real message.
    return sum(
        _estimate_tokens(item) for item in history if isinstance(item, (message.Message, message.ForkSummaryEntry))
    )


def _estimate_tokens(msg: message.Message | message.ForkSummaryEntry) -> int:
    chars = 0
    if isinstance(msg, message.ForkSummaryEntry):
        chars = len(FORK_SUMMARY_USER_PREFIX) + len(msg.summary)
        return max(1, (chars + 3) // 4)
    if isinstance(msg, message.UserMessage):
        chars = sum(len(part.text) for part in msg.parts if isinstance(part, message.TextPart))
        chars += _count_image_tokens(msg.parts)
    elif isinstance(msg, message.AssistantMessage):
        for part in msg.parts:
            if isinstance(part, (message.TextPart, message.ThinkingTextPart)):
                chars += len(part.text)
            elif isinstance(part, message.ToolCallPart):
                chars += len(part.tool_name) + len(part.arguments_json)
    elif isinstance(msg, message.ToolResultMessage):
        chars += len(msg.output_text)
        chars += _count_image_tokens(msg.parts)
    else:  # DeveloperMessage or SystemMessage
        chars += sum(len(part.text) for part in msg.parts if isinstance(part, message.TextPart))
    return max(1, (chars + 3) // 4)


def _count_image_tokens(parts: list[message.Part]) -> int:
    count = sum(1 for part in parts if isinstance(part, (message.ImageURLPart, message.ImageFilePart)))
    return count * _DEFAULT_IMAGE_TOKENS


def get_last_context_tokens(session: Session) -> int | None:
    for item in reversed(session.conversation_history):
        if not isinstance(item, message.AssistantMessage):
            continue
        if item.usage is None:
            continue
        if item.stop_reason in {"aborted", "error"}:
            continue
        usage = item.usage
        if usage.context_size is not None:
            return usage.context_size
        return usage.total_tokens
    return None


@dataclass
class CompactionRunOutcome:
    """Outcome populated by :func:`execute_compaction_with_fallback`."""

    profile: AgentProfile
    succeeded: bool = False
    error: Exception | None = None
    nothing_to_compact: bool = False


async def execute_compaction_with_fallback(
    *,
    session: Session,
    reason: CompactionReason,
    focus: str | None,
    get_compact_client: Callable[[AgentProfile], LLMClientABC],
    on_fallback: Callable[[str], tuple[AgentProfile, events.FallbackModelConfigWarnEvent] | None],
    outcome: CompactionRunOutcome,
    will_retry: bool,
    will_retry_on_error: bool = False,
    cancel: asyncio.Event | None = None,
    hygiene_state: ContextHygieneState | None = None,
    append_history: Callable[[list[message.HistoryEvent]], None] | None = None,
    on_applied: Callable[[], None] | None = None,
    compact_fn: Callable[..., Awaitable[CompactionResult]] = run_compaction,
) -> AsyncGenerator[events.Event]:
    """Run compaction with model-fallback retries, persisting entries and yielding lifecycle events."""
    session_id = session.id
    profile = outcome.profile
    request_log = LLMRequestLog()
    append = append_history if append_history is not None else session.append_history
    while True:
        try:
            log_debug(f"[Compact:{reason.value}] start", debug_type=DebugType.RESPONSE)
            compact_client = get_compact_client(profile)
            compaction = await compact_fn(
                session=session,
                reason=reason,
                focus=focus,
                llm_client=compact_client,
                cancel=cancel,
                main_profile=profile,
                request_log=request_log,
                hygiene_state=hygiene_state,
            )
            entry = compaction.to_entry(
                first_kept_line=session.line_index_of(compaction.first_kept_index),
            )
            log_debug(f"[Compact:{reason.value}] result", str(entry), debug_type=DebugType.RESPONSE)
            reset_attachment_loaded_flags(session.file_tracker)
            append([*request_log.ordered_entries, entry])
            if on_applied is not None:
                on_applied()
            yield events.CompactionEndEvent(
                session_id=session_id,
                reason=reason.value,
                aborted=False,
                will_retry=will_retry,
                tokens_before=compaction.tokens_before,
                kept_from_index=compaction.first_kept_index,
                summary=compaction.summary,
                kept_items_brief=compaction.kept_items_brief,
            )
            if compaction.fork_event is not None:
                yield compaction.fork_event
            outcome.succeeded = True
            return
        except asyncio.CancelledError:
            if cancel is not None:
                cancel.set()
            append_request_records(session, request_log)
            yield events.CompactionEndEvent(
                session_id=session_id,
                reason=reason.value,
                aborted=True,
                will_retry=will_retry,
            )
            raise
        except Exception as exc:
            fallback_result = on_fallback(str(exc))
            if fallback_result is not None:
                profile, fallback_event = fallback_result
                outcome.profile = profile
                yield fallback_event
                continue

            outcome.error = exc
            outcome.nothing_to_compact = isinstance(exc, ValueError) and str(exc).startswith("Nothing to compact")
            append_request_records(session, request_log)
            log_debug(
                f"[Compact:{reason.value}] error",
                str(exc.__class__.__name__),
                str(exc),
                traceback.format_exc(),
                debug_type=DebugType.RESPONSE,
            )
            yield events.CompactionEndEvent(
                session_id=session_id,
                reason=reason.value,
                aborted=True,
                will_retry=will_retry_on_error,
            )
            return
