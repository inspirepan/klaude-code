from __future__ import annotations

import asyncio
import random
import time
import traceback
from collections.abc import AsyncGenerator, Awaitable, Callable, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.attachments.collection import AttachmentUserInputs, collect_attachments
from klaude_code.agent.attachments.state import reset_attachment_loaded_flags
from klaude_code.agent.cache_break_detection import CacheBreakReport, CacheTracker
from klaude_code.agent.cache_warmer import CacheWarmer
from klaude_code.agent.compaction import (
    CompactionReason,
    fixed_thinking_budget,
    is_context_overflow,
    run_compaction,
    should_compact_threshold,
)
from klaude_code.agent.connectivity import is_connectivity_error
from klaude_code.agent.context_hygiene import (
    ContextHygieneState,
    apply_context_hygiene,
    prune_old_offloaded_tool_results,
)
from klaude_code.agent.context_usage import clamp_output_max_tokens, estimate_llm_input_tokens
from klaude_code.agent.handoff import HandoffManager, run_handoff
from klaude_code.agent.llm_request import LLMRequestLog, append_request_records
from klaude_code.agent.model_fallback import (
    build_fallback_model_config_warn,
    fallback_llm_client,
    is_fallbackable_llm_error,
)
from klaude_code.agent.runtime.llm import FallbackLLMClient, ModelFallback
from klaude_code.agent.step import StepError, StepExecutionContext, StepExecutor
from klaude_code.const import (
    DEFAULT_MAX_TOKENS,
    INITIAL_RETRY_DELAY_S,
    MAX_EMPTY_RESPONSE_RETRIES,
    MAX_FAILED_STEP_RETRIES,
    MAX_RETRY_DELAY_S,
    OFFLINE_RETRY_WINDOW_S,
)
from klaude_code.llm import LLMClientABC
from klaude_code.log import DebugType, log_debug
from klaude_code.prompts.messages import EMPTY_RESPONSE_CONTINUATION_PROMPT
from klaude_code.protocol import events, llm_param, message, user_interaction
from klaude_code.protocol.models import (
    FileChangeSummary,
    SubAgentState,
    TaskMetadata,
    TaskMetadataItem,
    Usage,
    build_file_changes_since,
)
from klaude_code.protocol.models.sub_agent import SubAgentExecutionModel
from klaude_code.session.session import Session
from klaude_code.tool import FileTracker, TodoContext, ToolABC, get_registry
from klaude_code.tool.core.context import PeerControlPort, RunSubtask, TaskControlPort
from klaude_code.tool.core.runner import ReadRepeatState
from klaude_code.tool.shell.task_manager import ShellTaskManager

_MAX_LENGTH_CONTINUATIONS = 2
_MIN_OUTPUT_TOKENS = 1_024
_LENGTH_CONTINUATION_PROMPT = (
    "The previous response reached its output token limit. Continue from where it stopped "
    "without repeating the answer. Re-emit any tool calls that were truncated, with complete arguments."
)
_PARTIAL_OUTPUT_NOTICE = "Partial completion: the response reached the output token limit after two continuations."

type RequestUserInteraction = Callable[
    [
        str,
        user_interaction.UserInteractionSource,
        user_interaction.UserInteractionRequestPayload,
        str | None,
    ],
    Awaitable[user_interaction.UserInteractionResponse],
]


class MetadataAccumulator:
    """Accumulates response metadata across multiple steps.

    Tracks usage statistics including tokens, latency, and throughput,
    merging them into a single aggregated result.
    """

    def __init__(self, model_name: str) -> None:
        self._main_agent = TaskMetadata(model_name=model_name)
        self._sub_agent_metadata: list[TaskMetadata] = []
        self._throughput_weighted_sum: float = 0.0
        self._throughput_tracked_tokens: int = 0
        self._first_token_latency_sum: float = 0.0
        self._first_token_latency_count: int = 0
        self._step_count: int = 0
        self.cache = CacheTracker()

    @property
    def prev_step_input_tokens(self) -> int:
        """Input token count from the most recent successful step."""
        return self.cache.prev_step_input_tokens

    # Convenience aliases so callers read through the same path.
    @property
    def last_step_cache_hit_rate(self) -> float | None:
        return self.cache.last_hit_rate

    @property
    def last_step_cached_tokens(self) -> int:
        return self.cache.last_cached_tokens

    @property
    def last_step_prev_input_tokens(self) -> int:
        return self.cache.last_prev_input_tokens

    def add(
        self, step_usage: Usage, *, model_label: str | None = None, provider_label: str | None = None
    ) -> CacheBreakReport | None:
        """Merge a step's usage into the accumulated state.

        Returns a ``CacheBreakReport`` when a prompt-prefix cache break is
        detected, ``None`` otherwise.
        """
        self._step_count += 1
        usage = step_usage

        if self._main_agent.usage is None:
            self._main_agent.usage = Usage()
        acc_usage = self._main_agent.usage

        TaskMetadata.merge_usage(acc_usage, usage)
        acc_usage.currency = usage.currency

        if usage.context_size is not None:
            acc_usage.context_size = usage.context_size
        if usage.context_limit is not None:
            acc_usage.context_limit = usage.context_limit
        if usage.max_tokens is not None:
            acc_usage.max_tokens = usage.max_tokens

        if usage.first_token_latency_ms is not None:
            self._first_token_latency_sum += usage.first_token_latency_ms
            self._first_token_latency_count += 1

        if usage.throughput_tps is not None:
            current_output = usage.output_tokens
            if current_output > 0:
                self._throughput_weighted_sum += usage.throughput_tps * current_output
                self._throughput_tracked_tokens += current_output

        cache_break = self.cache.update(usage)

        if usage.provider is not None:
            self._main_agent.provider = usage.provider
        if usage.model_name:
            self._main_agent.model_name = usage.model_name
        self._main_agent.model_label = model_label
        self._main_agent.provider_label = provider_label

        return cache_break

    def add_sub_agent_metadata(self, sub_agent_metadata: TaskMetadata) -> None:
        """Add sub-agent task metadata to the accumulated state."""
        self._sub_agent_metadata.append(sub_agent_metadata)

    def get_partial(self, task_duration_s: float) -> TaskMetadata | None:
        """Return a snapshot of main agent metadata without modifying accumulator state.

        Returns None if no usage data has been accumulated yet.
        """
        if self._main_agent.usage is None:
            return None

        usage_copy = self._main_agent.usage.model_copy(deep=False)

        if self._throughput_tracked_tokens > 0:
            usage_copy.throughput_tps = self._throughput_weighted_sum / self._throughput_tracked_tokens
        else:
            usage_copy.throughput_tps = None

        if self._first_token_latency_count > 0:
            usage_copy.first_token_latency_ms = self._first_token_latency_sum / self._first_token_latency_count
        else:
            usage_copy.first_token_latency_ms = None

        usage_copy.cache_hit_rate = self.cache.avg_hit_rate

        return self._main_agent.model_copy(
            update={"usage": usage_copy, "task_duration_s": task_duration_s, "step_count": self._step_count}
        )

    def get_partial_item(self, task_duration_s: float) -> TaskMetadataItem | None:
        """Return a snapshot of full metadata (main + sub-agents) without modifying state.

        Returns None if no usage data has been accumulated yet.
        """
        main_agent = self.get_partial(task_duration_s)
        if main_agent is None:
            return None

        return TaskMetadataItem(
            main_agent=main_agent,
            sub_agent_task_metadata=list(self._sub_agent_metadata),
        )

    def finalize(self, task_duration_s: float) -> TaskMetadataItem:
        """Return the final accumulated metadata with computed throughput and duration."""
        if self._main_agent.usage is not None:
            if self._throughput_tracked_tokens > 0:
                self._main_agent.usage.throughput_tps = self._throughput_weighted_sum / self._throughput_tracked_tokens
            else:
                self._main_agent.usage.throughput_tps = None

            if self._first_token_latency_count > 0:
                self._main_agent.usage.first_token_latency_ms = (
                    self._first_token_latency_sum / self._first_token_latency_count
                )
            else:
                self._main_agent.usage.first_token_latency_ms = None

            self._main_agent.usage.cache_hit_rate = self.cache.avg_hit_rate

        self._main_agent.task_duration_s = task_duration_s
        self._main_agent.step_count = self._step_count
        return TaskMetadataItem(main_agent=self._main_agent, sub_agent_task_metadata=self._sub_agent_metadata)


@dataclass
class SessionContext:
    """Shared session-level context for task and step execution.

    Contains common fields that both TaskExecutionContext and StepExecutionContext need.
    """

    session_id: str
    work_dir: Path
    get_conversation_history: Callable[[], list[message.HistoryEvent]]
    append_history: Callable[[Sequence[message.HistoryEvent]], None]
    file_tracker: FileTracker
    file_change_summary: FileChangeSummary
    todo_context: TodoContext
    run_subtask: RunSubtask | None
    request_user_interaction: RequestUserInteraction | None
    prompt_cache_key: str | None = None
    shell_task_manager: ShellTaskManager | None = None
    task_control: TaskControlPort | None = None
    peer_control: PeerControlPort | None = None
    pending_input_activity: asyncio.Event | None = None
    read_repeat_state: ReadRepeatState = field(default_factory=ReadRepeatState)


@dataclass
class TaskExecutionContext:
    """Execution context required to run a task."""

    session: Session
    session_ctx: SessionContext
    profile: AgentProfile
    tool_registry: dict[str, type[ToolABC]]
    sub_agent_state: SubAgentState | None
    # LLM client for compaction (uses main if not set)
    compact_llm_client: LLMClientABC | None = None
    apply_llm_client_change: Callable[[LLMClientABC], AgentProfile] | None = None
    inject_pending_inputs: Callable[[], AsyncGenerator[events.Event]] | None = None
    inject_follow_up: Callable[[], AsyncGenerator[events.Event]] | None = None
    hygiene_state: ContextHygieneState = field(default_factory=ContextHygieneState)
    cache_warmer: CacheWarmer | None = None


def _build_task_file_change_summary(
    before: FileChangeSummary, after: FileChangeSummary
) -> message.TaskFileChangeSummaryEntry | None:
    files = build_file_changes_since(before, after)
    if not files:
        return None
    return message.TaskFileChangeSummaryEntry(files=files)


class _HandoffAborted(Exception):
    """Internal signal: handoff failed and the task should return."""


@dataclass
class _CompactionRunResult:
    """Mutable holder for the outcome of a threshold/overflow compaction run.

    Communicates control-flow signals back to the caller of the shared
    ``TaskExecutor._run_compaction_with_fallback`` generator, since async
    generators cannot return a value.
    """

    succeeded: bool = False
    error: Exception | None = None
    nothing_to_compact: bool = False
    profile: AgentProfile | None = None


@dataclass(frozen=True)
class _StepPreflight:
    history: list[message.HistoryEvent]
    max_tokens: int | None
    should_compact: bool
    output_error: str | None


class TaskExecutor:
    """Executes a complete task (multiple steps until no more tool calls).

    Manages task-level state like metadata accumulation and retry logic.
    """

    def __init__(self, context: TaskExecutionContext) -> None:
        self._context = context
        self._current_step: StepExecutor | None = None
        self._started_at: float = 0.0
        self._metadata_accumulator: MetadataAccumulator | None = None
        self._handoff_manager: HandoffManager | None = None
        self._current_user_input_text: str | None = None
        self._task_visible_output_started = False
        self._last_interrupt_show_notice = True
        self._last_interrupt_prefill_text: str | None = None
        self._attachment_history_index = 0
        self._attachment_user_messages: list[message.UserMessage] = []
        self._admitted_attachment_inputs: list[message.UserMessage] = []
        self._refresh_attachment_inputs = False

    def _start_cache_warming(self, client: LLMClientABC, param: llm_param.LLMCallParameter) -> None:
        ctx = self._context
        if ctx.cache_warmer is None:
            return
        prefix = tuple(ctx.session.conversation_history)

        def is_current() -> bool:
            history = ctx.session.conversation_history
            # Real output and tool results extend the cached prefix.
            return (
                ctx.profile.llm_client is client
                and len(history) >= len(prefix)
                and all(old is new for old, new in zip(prefix, history, strict=False))
                and not any(
                    isinstance(item, (message.CompactionEntry, message.RewindEntry, message.RetractEntry))
                    for item in history[len(prefix) :]
                )
            )

        ctx.cache_warmer.start(client, param, is_current=is_current)

    def include_attachment_inputs(self, items: Sequence[message.UserMessage]) -> None:
        self._admitted_attachment_inputs.extend(items)

    def _preflight_step(self, profile: AgentProfile, cache: CacheTracker) -> _StepPreflight:
        ctx = self._context
        state = ctx.hygiene_state
        previous_watermark = state.folded_up_to_index
        history = apply_context_hygiene(ctx.session, state=state)
        if state.folded_up_to_index != previous_watermark:
            cache.notify_compaction()

        config = profile.llm_client.get_llm_config()
        input_tokens = estimate_llm_input_tokens(
            history, system_prompt=profile.system_prompt, tools=profile.tools, supports_vision=config.supports_vision
        )
        requested = config.max_tokens if config.max_tokens is not None else DEFAULT_MAX_TOKENS
        minimum_valid_output = fixed_thinking_budget(config) + 1
        budget = clamp_output_max_tokens(
            requested,
            input_tokens,
            config.context_limit,
            min_output_floor=max(minimum_valid_output, min(requested, _MIN_OUTPUT_TOKENS)),
        )
        max_tokens = budget.max_tokens if budget.max_tokens < requested else None
        threshold = ctx.sub_agent_state is None and should_compact_threshold(
            session=ctx.session,
            config=None,
            llm_config=config,
            estimated_input_tokens=input_tokens,
        )
        output_error = None
        if requested < minimum_valid_output:
            output_error = "The model's max_tokens must exceed its fixed thinking budget."
        elif budget.max_tokens < minimum_valid_output:
            output_error = "The context window has no room for the model's minimum output."
        return _StepPreflight(
            history=history,
            max_tokens=max_tokens,
            should_compact=requested >= minimum_valid_output and (threshold or budget.should_compact),
            output_error=output_error,
        )

    async def _collect_and_append_attachments(self) -> list[events.DeveloperMessageEvent]:
        ctx = self._context
        new_inputs = [
            item
            for item in ctx.session.conversation_history[self._attachment_history_index :]
            if isinstance(item, message.UserMessage)
        ]
        self._attachment_history_index = len(ctx.session.conversation_history)
        if self._admitted_attachment_inputs:
            admitted_ids = {item.id for item in self._admitted_attachment_inputs}
            new_inputs = [item for item in new_inputs if item.id not in admitted_ids]
            new_inputs.extend(self._admitted_attachment_inputs)
            self._admitted_attachment_inputs = []
        if new_inputs:
            self._attachment_user_messages = new_inputs
        user_messages = self._attachment_user_messages if new_inputs or self._refresh_attachment_inputs else []
        attachment_results = await collect_attachments(
            ctx.session,
            ctx.profile.attachments,
            user_inputs=AttachmentUserInputs(messages=user_messages, refresh=self._refresh_attachment_inputs),
        )
        manager = ctx.session_ctx.shell_task_manager
        if manager is not None:
            tasks = await manager.list_tasks(ctx.session.id, work_dir=ctx.session.work_dir)
            active = [task for task in tasks if task.status in ("running", "stopping")]
            if active:
                # Runtime-owned identifiers only; command/log text is untrusted.
                summary = "\n".join(f"- {task.task_id}: {task.status}; log: {task.output_path}" for task in active)
                attachment_results.append(
                    message.DeveloperMessage(
                        parts=[message.TextPart(text=f"Active background shell tasks in this session:\n{summary}")]
                    )
                )
        if self._refresh_attachment_inputs:
            # Refresh tracker state without repeating attachments that survived compaction.
            retained = [item for item in ctx.session.get_llm_history() if isinstance(item, message.DeveloperMessage)]
            attachment_results = [
                item
                for item in attachment_results
                if not any(
                    item.parts == existing.parts and item.attachment_position == existing.attachment_position
                    for existing in retained
                )
            ]
        self._refresh_attachment_inputs = False
        events_to_emit: list[events.DeveloperMessageEvent] = []
        for item in attachment_results:
            events_to_emit.append(events.DeveloperMessageEvent(session_id=ctx.session_ctx.session_id, item=item))
        ctx.session.append_history(attachment_results)
        return events_to_emit

    @property
    def last_interrupt_show_notice(self) -> bool:
        return self._last_interrupt_show_notice

    def take_interrupt_prefill_text(self) -> str | None:
        text = self._last_interrupt_prefill_text
        self._last_interrupt_prefill_text = None
        return text

    def get_partial_metadata(self) -> TaskMetadata | None:
        """Get the currently accumulated metadata without finalizing.

        Returns partial metadata that can be used if the task is interrupted.
        """
        if self._metadata_accumulator is None or self._started_at <= 0:
            return None
        task_duration_s = time.perf_counter() - self._started_at
        return self._metadata_accumulator.get_partial(task_duration_s)

    def _record_model_fallback(
        self, fallback: ModelFallback, error_message: str, *, execution_model_changed: bool
    ) -> events.FallbackModelConfigWarnEvent:
        ctx = self._context
        state = ctx.sub_agent_state
        entry, event = build_fallback_model_config_warn(
            session_id=ctx.session_ctx.session_id,
            sub_agent_type=state.sub_agent_type if state is not None else None,
            fallback=fallback,
            error_message=error_message,
        )
        if state is not None and execution_model_changed:
            candidate = fallback.to_candidate
            entry.execution_model = event.execution_model = SubAgentExecutionModel(
                model_id=candidate.llm_config.model_id,
                effort=candidate.llm_config.effective_effort,
                model_label=candidate.model_label,
            )
        ctx.session_ctx.append_history([entry])
        return event

    def _fallback_model(self, error_message: str) -> tuple[AgentProfile, events.FallbackModelConfigWarnEvent] | None:
        ctx = self._context
        client = ctx.profile.llm_client
        fallback = fallback_llm_client(client, error_message)
        if fallback is None:
            return None

        if ctx.apply_llm_client_change is not None:
            new_profile = ctx.apply_llm_client_change(client)
        else:
            new_profile = AgentProfile(
                llm_client=client,
                system_prompt=ctx.profile.system_prompt,
                tools=ctx.profile.tools,
                attachments=ctx.profile.attachments,
            )
        ctx.profile = new_profile
        ctx.tool_registry = _build_tool_registry(new_profile.tools)

        return new_profile, self._record_model_fallback(fallback, error_message, execution_model_changed=True)

    def _fallback_compact_model(
        self, error_message: str
    ) -> tuple[AgentProfile, events.FallbackModelConfigWarnEvent] | None:
        ctx = self._context
        client = ctx.compact_llm_client or ctx.profile.llm_client
        fallback = fallback_llm_client(client, error_message)
        if fallback is None:
            return None

        execution_model_changed = client is ctx.profile.llm_client
        if execution_model_changed:
            if ctx.apply_llm_client_change is not None:
                new_profile = ctx.apply_llm_client_change(client)
            else:
                new_profile = AgentProfile(
                    llm_client=client,
                    system_prompt=ctx.profile.system_prompt,
                    tools=ctx.profile.tools,
                    attachments=ctx.profile.attachments,
                )
            ctx.profile = new_profile
            ctx.tool_registry = _build_tool_registry(new_profile.tools)
        else:
            new_profile = ctx.profile

        return new_profile, self._record_model_fallback(
            fallback, error_message, execution_model_changed=execution_model_changed
        )

    def on_interrupt(self) -> list[events.Event]:
        """Handle an interrupt by finalizing the current step and persisting partial metadata.

        This method synthesizes best-effort UI/history events for an interrupted
        task, but it does not cancel the outer asyncio task.
        """
        ui_events: list[events.Event] = []
        had_aborted_assistant_message = False
        history_len_before = len(self._context.session.conversation_history)
        show_notice = self._task_visible_output_started
        if self._current_step is not None:
            show_notice = show_notice or getattr(self._current_step, "should_show_interrupt_notice", True)
            for evt in self._current_step.on_interrupt():
                # Collect sub-agent task metadata from cancelled tool results
                if (
                    isinstance(evt, events.ToolResultEvent)
                    and evt.task_metadata is not None
                    and self._metadata_accumulator is not None
                ):
                    self._metadata_accumulator.add_sub_agent_metadata(evt.task_metadata)
                ui_events.append(evt)
            self._current_step = None

            new_items = self._context.session.conversation_history[history_len_before:]
            had_aborted_assistant_message = any(
                isinstance(item, message.AssistantMessage) and item.stop_reason == "aborted" for item in new_items
            )

        self._last_interrupt_show_notice = show_notice
        if not show_notice and self._current_user_input_text and self._current_user_input_text.strip():
            self._last_interrupt_prefill_text = self._current_user_input_text
        else:
            self._last_interrupt_prefill_text = None

        if not had_aborted_assistant_message:
            self._context.session_ctx.append_history([message.InterruptEntry(show_notice=show_notice)])

        # Preserve usage for session statistics and render the interrupted
        # task as a distinct partial metadata entry.
        if self._metadata_accumulator is not None and self._started_at > 0:
            task_duration_s = time.perf_counter() - self._started_at
            accumulated = self._metadata_accumulator.get_partial_item(task_duration_s)
            if accumulated is not None:
                accumulated.is_partial = True
                self._context.session_ctx.append_history([accumulated])
                ui_events.append(
                    events.TaskMetadataEvent(
                        metadata=accumulated,
                        session_id=self._context.session_ctx.session_id,
                        is_partial=True,
                    )
                )

        return ui_events

    async def _run_compaction_with_fallback(
        self,
        *,
        reason: CompactionReason,
        profile: AgentProfile,
        metadata_accumulator: MetadataAccumulator,
        will_retry: bool,
        result: _CompactionRunResult,
    ) -> AsyncGenerator[events.Event]:
        """Run a single threshold/overflow compaction with model-fallback retries.

        Shared loop for the THRESHOLD and OVERFLOW paths. On success applies the
        compaction entry and yields ``CompactionEndEvent``.
        On a non-fallbackable failure it yields the aborted ``CompactionEndEvent``
        and records the error in ``result`` so the caller can emit the
        reason-specific ``ErrorEvent`` and choose its control flow. ``result`` also
        carries the possibly fallback-updated profile back to the caller.
        """
        ctx = self._context
        session_ctx = ctx.session_ctx
        result.profile = profile
        if ctx.cache_warmer is not None:
            ctx.cache_warmer.cancel("conversation context changed")
        # One log across the fallback retries; owned here so the records of a
        # failed attempt still reach history.
        request_log = LLMRequestLog()
        while True:
            try:
                log_debug(f"[Compact:{reason.value}] start", debug_type=DebugType.RESPONSE)
                compact_client = ctx.compact_llm_client or profile.llm_client
                compaction = await run_compaction(
                    session=ctx.session,
                    reason=reason,
                    focus=None,
                    llm_client=compact_client,
                    llm_config=compact_client.get_llm_config(),
                    main_profile=profile,
                    request_log=request_log,
                    hygiene_state=ctx.hygiene_state,
                )
                entry = compaction.to_entry(
                    first_kept_line=ctx.session.line_index_of(compaction.first_kept_index),
                )
                log_debug(f"[Compact:{reason.value}] result", str(entry), debug_type=DebugType.RESPONSE)
                reset_attachment_loaded_flags(ctx.session.file_tracker)
                self._refresh_attachment_inputs = True
                session_ctx.append_history([*request_log.ordered_entries, entry])
                metadata_accumulator.cache.notify_compaction()
                yield events.CompactionEndEvent(
                    session_id=session_ctx.session_id,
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
                result.succeeded = True
                return
            except asyncio.CancelledError:
                append_request_records(ctx.session, request_log)
                yield events.CompactionEndEvent(
                    session_id=session_ctx.session_id,
                    reason=reason.value,
                    aborted=True,
                    will_retry=will_retry,
                )
                raise
            except Exception as e:
                fallback_result = self._fallback_compact_model(str(e))
                if fallback_result is not None:
                    profile, fallback_event = fallback_result
                    result.profile = profile
                    metadata_accumulator.cache.notify_compaction()
                    yield fallback_event
                    continue

                result.error = e
                result.nothing_to_compact = isinstance(e, ValueError) and str(e).startswith("Nothing to compact")
                append_request_records(ctx.session, request_log)
                log_debug(
                    f"[Compact:{reason.value}] error",
                    str(e.__class__.__name__),
                    str(e),
                    traceback.format_exc(),
                    debug_type=DebugType.RESPONSE,
                )
                yield events.CompactionEndEvent(
                    session_id=session_ctx.session_id,
                    reason=reason.value,
                    aborted=True,
                    will_retry=False,
                )
                return

    async def _run_handoff(
        self,
        *,
        goal: str,
        profile: AgentProfile,
        metadata_accumulator: MetadataAccumulator,
    ) -> AsyncGenerator[events.Event]:
        """Run a pending handoff, yielding compaction-style events.

        Returns normally on success; the caller continues the task loop. On
        failure it yields the aborted ``CompactionEndEvent`` plus an
        ``ErrorEvent`` and raises ``_HandoffAborted`` so the caller can return.
        ``asyncio.CancelledError`` propagates after emitting the aborted event.
        """
        ctx = self._context
        session_ctx = ctx.session_ctx
        if ctx.cache_warmer is not None:
            ctx.cache_warmer.cancel("conversation context changed")
        try:
            log_debug("[Handoff] start", debug_type=DebugType.RESPONSE)
            compact_client = ctx.compact_llm_client or profile.llm_client
            result = await run_handoff(
                session=ctx.session,
                goal=goal,
                llm_client=compact_client,
                llm_config=compact_client.get_llm_config(),
                main_profile=profile,
            )
            entry = result.to_entry(first_kept_line=ctx.session.line_index_of(result.first_kept_index))
            log_debug("[Handoff] result", str(entry), debug_type=DebugType.RESPONSE)
            reset_attachment_loaded_flags(ctx.session.file_tracker)
            self._refresh_attachment_inputs = True
            session_ctx.append_history([entry])
            metadata_accumulator.cache.notify_compaction()
            yield events.CompactionEndEvent(
                session_id=session_ctx.session_id,
                reason="handoff",
                aborted=False,
                will_retry=False,
                tokens_before=result.tokens_before,
                kept_from_index=result.first_kept_index,
                summary=result.summary,
                kept_items_brief=result.kept_items_brief,
            )
            if result.fork_event is not None:
                yield result.fork_event
        except asyncio.CancelledError:
            yield events.CompactionEndEvent(
                session_id=session_ctx.session_id,
                reason="handoff",
                aborted=True,
                will_retry=False,
            )
            raise
        except Exception as e:
            log_debug(
                "[Handoff] error",
                str(e.__class__.__name__),
                str(e),
                traceback.format_exc(),
                debug_type=DebugType.RESPONSE,
            )
            yield events.CompactionEndEvent(
                session_id=session_ctx.session_id,
                reason="handoff",
                aborted=True,
                will_retry=False,
            )
            yield events.ErrorEvent(
                error_message=f"Handoff failed: {e}",
                can_retry=False,
                session_id=session_ctx.session_id,
            )
            raise _HandoffAborted from e

    async def run(self, user_input: message.UserInputPayload) -> AsyncGenerator[events.Event]:
        """Execute the task, yielding events as they occur."""
        warmer = self._context.cache_warmer
        try:
            async with aclosing(self._run(user_input)) as events_iter:
                async for event in events_iter:
                    yield event
        except BaseException:
            if warmer is not None:
                warmer.cancel()
            raise
        finally:
            if warmer is not None:
                warmer.on_agent_settled()

    async def _run(self, user_input: message.UserInputPayload) -> AsyncGenerator[events.Event]:
        ctx = self._context
        session_ctx = ctx.session_ctx
        self._started_at = time.perf_counter()
        self._current_user_input_text = (
            user_input.text
            if user_input.source not in {"shell_completion", "task_completion", "peer_message"}
            else None
        )
        self._task_visible_output_started = False
        self._last_interrupt_show_notice = True
        self._last_interrupt_prefill_text = None
        # Only the current turn and later admissions can introduce references.
        history = ctx.session.conversation_history
        self._attachment_history_index = next(
            (i for i in range(len(history) - 1, -1, -1) if isinstance(history[i], message.UserMessage)),
            len(history),
        )
        file_change_baseline = session_ctx.file_change_summary.model_copy(deep=True)

        if ctx.sub_agent_state is None:
            self._handoff_manager = HandoffManager()

        client = ctx.profile.llm_client
        llm_config = client.get_llm_config()
        effort = llm_config.effective_effort
        ctx.session.model_effort = effort
        yield events.TaskStartEvent(
            session_id=session_ctx.session_id,
            sub_agent_state=ctx.sub_agent_state,
            model_id=llm_config.model_id,
            model_label=client.active_candidate.model_label
            if ctx.sub_agent_state is not None and isinstance(client, FallbackLLMClient)
            else None,
            effort=effort,
            parent_session_id=ctx.session.parent_session_id,
        )
        del user_input  # Persisted by the operation handler before launching the task.

        profile = ctx.profile
        self._metadata_accumulator = MetadataAccumulator(model_name=profile.llm_client.model_name)
        metadata_accumulator = self._metadata_accumulator
        metadata_accumulator.cache.restore_previous_usage(ctx.session.last_request_usage)

        skip_threshold_compaction = False
        empty_response_retries = 0
        length_segments: list[str] = []
        length_continuations = 0
        length_budget_exhausted = False

        while True:
            step: StepExecutor | None = None
            step_succeeded = False
            last_error_message: str | None = None
            failed_attempts = 0
            unreachable_since: float | None = None
            unreachable_attempts = 0
            effort_override: Literal["high", "medium"] | None = None
            effort_downgrades = 0
            attempted_compaction = False

            while failed_attempts <= MAX_FAILED_STEP_RETRIES:
                # Includes the first request and requests after compaction/backoff.
                if ctx.inject_pending_inputs is not None:
                    async for event in ctx.inject_pending_inputs():
                        yield event
                # Admissions during idle startup, compaction, or backoff must
                # have their references loaded before this request.
                for event in await self._collect_and_append_attachments():
                    yield event
                preflight = self._preflight_step(profile, metadata_accumulator.cache)
                if preflight.should_compact:
                    if prune_old_offloaded_tool_results(ctx.session, state=ctx.hygiene_state) > 0:
                        metadata_accumulator.cache.notify_compaction()
                        preflight = self._preflight_step(profile, metadata_accumulator.cache)
                    if preflight.should_compact and not attempted_compaction and not skip_threshold_compaction:
                        attempted_compaction = True
                        yield events.CompactionStartEvent(
                            session_id=session_ctx.session_id,
                            reason=CompactionReason.THRESHOLD.value,
                        )
                        threshold_result = _CompactionRunResult()
                        async for event in self._run_compaction_with_fallback(
                            reason=CompactionReason.THRESHOLD,
                            profile=profile,
                            metadata_accumulator=metadata_accumulator,
                            will_retry=False,
                            result=threshold_result,
                        ):
                            yield event
                        assert threshold_result.profile is not None
                        profile = threshold_result.profile
                        if not threshold_result.succeeded and not threshold_result.nothing_to_compact:
                            skip_threshold_compaction = True
                            yield events.ErrorEvent(
                                error_message=f"Compaction failed, continuing without compaction: {threshold_result.error}",
                                can_retry=True,
                                session_id=session_ctx.session_id,
                            )
                        continue
                if preflight.output_error is not None:
                    error_message = preflight.output_error
                    yield events.ErrorEvent(
                        error_message=error_message, can_retry=False, session_id=session_ctx.session_id
                    )
                    if ctx.sub_agent_state is not None:
                        raise RuntimeError(error_message)
                    return
                step_context = StepExecutionContext(
                    session_ctx=session_ctx,
                    llm_client=profile.llm_client,
                    system_prompt=profile.system_prompt,
                    tools=profile.tools,
                    tool_registry=ctx.tool_registry,
                    sub_agent_state=ctx.sub_agent_state,
                    handoff_manager=self._handoff_manager,
                    prev_step_input_tokens=metadata_accumulator.prev_step_input_tokens,
                    cache_tracker=metadata_accumulator.cache,
                    reasoning_effort_override=effort_override,
                    request_history=preflight.history,
                    max_tokens=preflight.max_tokens,
                    on_llm_request=self._start_cache_warming if ctx.cache_warmer is not None else None,
                )

                step = StepExecutor(step_context)
                self._current_step = step
                current_effort = effort_override or profile.llm_client.get_llm_config().effective_effort
                lower_effort = _lower_reasoning_effort(current_effort) if effort_downgrades < 2 else None

                try:
                    async for e in step.run():
                        match e:
                            case events.AssistantTextDeltaEvent() if e.content:
                                self._task_visible_output_started = True
                            case events.ResponseCompleteEvent() if e.content:
                                self._task_visible_output_started = True
                            case events.ToolCallStartEvent() | events.ToolCallEvent() | events.ToolResultEvent():
                                self._task_visible_output_started = True
                            case events.ToolOutputDeltaEvent() if e.content:
                                self._task_visible_output_started = True
                            case _:
                                pass
                        match e:
                            case events.ResponseCompleteEvent() as am:
                                yield am
                            case events.UsageEvent() as e:
                                client = step_context.llm_client
                                candidate = client.active_candidate if isinstance(client, FallbackLLMClient) else None
                                cache_break = metadata_accumulator.add(
                                    e.usage,
                                    model_label=candidate.model_label if candidate is not None else None,
                                    provider_label=candidate.provider_label if candidate is not None else None,
                                )
                                yield e
                                if metadata_accumulator.last_step_cache_hit_rate is not None:
                                    cache_hit_entry = message.CacheHitRateEntry(
                                        cache_hit_rate=metadata_accumulator.last_step_cache_hit_rate,
                                        cached_tokens=metadata_accumulator.last_step_cached_tokens,
                                        prev_step_input_tokens=metadata_accumulator.last_step_prev_input_tokens,
                                    )
                                    session_ctx.append_history([cache_hit_entry])
                                    yield events.CacheHitRateEvent(
                                        session_id=session_ctx.session_id,
                                        cache_hit_rate=metadata_accumulator.last_step_cache_hit_rate,
                                        cached_tokens=metadata_accumulator.last_step_cached_tokens,
                                        prev_step_input_tokens=metadata_accumulator.last_step_prev_input_tokens,
                                    )
                                if cache_break is not None:
                                    try:
                                        report_path = cache_break.write_report()
                                        msg = cache_break.format_message(report_path)
                                    except OSError:
                                        msg = cache_break.format_message()
                                    yield events.ErrorEvent(
                                        session_id=session_ctx.session_id,
                                        error_message=msg,
                                        compact_message=cache_break.compact_summary,
                                        can_retry=True,
                                    )
                            case events.ToolResultEvent() as e:
                                # Collect sub-agent task metadata from tool results
                                if e.task_metadata is not None:
                                    metadata_accumulator.add_sub_agent_metadata(e.task_metadata)
                                yield e
                            case _:
                                yield e

                    if lower_effort is not None and step.reached_output_limit and step.reasoning_only:
                        effort_override = lower_effort
                        effort_downgrades += 1
                        yield _retry_notice(
                            f"Reasoning reached the output token limit, retrying with {lower_effort} effort",
                            None,
                            session_ctx.session_id,
                        )
                        continue
                    step_succeeded = True
                    break
                except StepError as e:
                    last_error_message = str(e)
                    stream_error = e.stream_error
                    # A step that streamed part of an answer before dropping
                    # appended that partial text to history for continuation, so
                    # retrying it again is not free: those attempts stay on the
                    # bounded budget even when the drop looks like a transport
                    # failure.
                    endpoint_unreachable = is_connectivity_error(stream_error) and not step.preserved_partial_output
                    if not endpoint_unreachable:
                        # Any answer from the endpoint, even an error one, ends
                        # the unreachable stretch.
                        unreachable_since = None
                        unreachable_attempts = 0
                    if is_context_overflow(last_error_message):
                        yield events.CompactionStartEvent(
                            session_id=session_ctx.session_id,
                            reason=CompactionReason.OVERFLOW.value,
                        )
                        overflow_result = _CompactionRunResult()
                        async for event in self._run_compaction_with_fallback(
                            reason=CompactionReason.OVERFLOW,
                            profile=profile,
                            metadata_accumulator=metadata_accumulator,
                            will_retry=True,
                            result=overflow_result,
                        ):
                            yield event
                        assert overflow_result.profile is not None
                        profile = overflow_result.profile
                        if not overflow_result.succeeded:
                            error_message = f"{last_error_message}\nCompaction failed while recovering from context overflow: {overflow_result.error}"
                            yield events.ErrorEvent(
                                error_message=error_message,
                                can_retry=False,
                                session_id=session_ctx.session_id,
                            )
                            if ctx.sub_agent_state is not None:
                                raise RuntimeError(error_message) from overflow_result.error
                            return
                        attempted_compaction = True
                        failed_attempts += 1
                        continue

                    fallback_result = self._fallback_model(last_error_message)
                    if fallback_result is not None:
                        profile, fallback_event = fallback_result
                        metadata_accumulator.cache.notify_compaction()
                        failed_attempts = 0
                        effort_override = None
                        attempted_compaction = False
                        yield fallback_event
                        continue
                    if is_fallbackable_llm_error(last_error_message):
                        break

                    if (
                        stream_error.retryable is False
                        or stream_error.error_kind in {"invalid_request", "auth"}
                        or "invalid assistant message: content or tool_calls must be set" in last_error_message.lower()
                    ):
                        # Replaying the same invalid history cannot recover this request.
                        yield events.ErrorEvent(
                            error_message=last_error_message,
                            can_retry=False,
                            session_id=session_ctx.session_id,
                        )
                        return

                    if lower_effort is not None and stream_error.error_kind == "timeout" and step.reasoning_only:
                        effort_override = lower_effort
                        effort_downgrades += 1
                        yield _retry_notice(
                            f"Reasoning stream timed out, retrying with {lower_effort} effort",
                            last_error_message,
                            session_ctx.session_id,
                        )
                        continue

                    if endpoint_unreachable:
                        # The endpoint was never reached, so this failure says
                        # nothing about the request. Spending the step budget on
                        # it kills a task left running across an OS suspend long
                        # before the user is back. The budget is monotonic time,
                        # which does not advance while the machine is suspended,
                        # so it measures awake time without a reachable endpoint.
                        now = time.monotonic()
                        if unreachable_since is None:
                            unreachable_since = now
                        unreachable_for = now - unreachable_since
                        if unreachable_for >= OFFLINE_RETRY_WINDOW_S:
                            break
                        unreachable_attempts += 1
                        delay = _retry_delay_seconds(unreachable_attempts)
                        yield _retry_notice(
                            f"Endpoint unreachable for {unreachable_for:.0f}s, retrying in {delay:.1f}s",
                            last_error_message,
                            session_ctx.session_id,
                        )
                        await asyncio.sleep(delay)
                        continue

                    if failed_attempts < MAX_FAILED_STEP_RETRIES:
                        retry_number = failed_attempts + 1
                        delay = _retry_delay_seconds(retry_number)
                        if stream_error.retry_after_s is not None and (
                            stream_error.error_kind == "rate_limit" or stream_error.status_code == 503
                        ):
                            delay = max(delay, min(stream_error.retry_after_s, message.MAX_RETRY_AFTER_S))
                        yield _retry_notice(
                            f"Retrying {retry_number}/{MAX_FAILED_STEP_RETRIES} in {delay:.1f}s",
                            last_error_message,
                            session_ctx.session_id,
                        )
                        failed_attempts += 1
                        await asyncio.sleep(delay)
                        continue
                    break
                finally:
                    self._current_step = None

            if not step_succeeded:
                if last_error_message and is_fallbackable_llm_error(last_error_message):
                    final_error = "Step failed after model fallback candidates were exhausted."
                elif unreachable_since is not None:
                    final_error = (
                        f"Endpoint stayed unreachable for {OFFLINE_RETRY_WINDOW_S / 60:.0f} minutes of awake time."
                    )
                else:
                    final_error = f"Step failed after {MAX_FAILED_STEP_RETRIES} retries."
                log_debug(f"Aborting task: {final_error}", debug_type=DebugType.EXECUTION)
                if last_error_message:
                    final_error = f"{last_error_message}\n{final_error}"
                yield events.ErrorEvent(error_message=final_error, can_retry=False, session_id=session_ctx.session_id)
                return

            reached_output_limit = step is not None and step.reached_output_limit
            if reached_output_limit and step is not None:
                length_segments.append(step.task_result)
                if length_continuations >= _MAX_LENGTH_CONTINUATIONS:
                    length_budget_exhausted = True
                    break
                length_continuations += 1
                session_ctx.append_history(
                    [message.UserMessage(parts=message.text_parts_from_str(_LENGTH_CONTINUATION_PROMPT))]
                )

            # A completed stream/tool batch is the safe insertion boundary.
            injected_input = False
            if ctx.inject_pending_inputs is not None:
                async for event in ctx.inject_pending_inputs():
                    if isinstance(event, events.UserMessageEvent):
                        injected_input = True
                    yield event

            if reached_output_limit:
                empty_response_retries = 0
                continue

            if self._handoff_manager is not None:
                pending_handoff = self._handoff_manager.fetch_pending()
                if pending_handoff is not None:
                    yield events.CompactionStartEvent(
                        session_id=session_ctx.session_id,
                        reason="handoff",
                    )
                    try:
                        async for event in self._run_handoff(
                            goal=pending_handoff.goal,
                            profile=profile,
                            metadata_accumulator=metadata_accumulator,
                        ):
                            yield event
                    except _HandoffAborted:
                        return
                    continue

            if step is None or step.task_finished:
                if injected_input:
                    empty_response_retries = 0
                    continue
                # Empty response (no text, no tool calls): often caused by transient
                # provider issues returning an empty stream. Inject a continuation
                # prompt so the model can resume or explicitly signal completion
                # with a final response, rather than silently ending the task.
                if (
                    step is not None
                    and step.continue_agent
                    and not step.task_result.strip()
                    and empty_response_retries < MAX_EMPTY_RESPONSE_RETRIES
                ):
                    empty_response_retries += 1
                    log_debug(
                        "[EmptyResponse] injecting continuation prompt",
                        f"attempt {empty_response_retries}/{MAX_EMPTY_RESPONSE_RETRIES}",
                        debug_type=DebugType.RESPONSE,
                    )
                    yield events.ErrorEvent(
                        error_message=(
                            f"Empty response from model, retrying {empty_response_retries}/{MAX_EMPTY_RESPONSE_RETRIES}"
                        ),
                        can_retry=True,
                        session_id=session_ctx.session_id,
                    )
                    session_ctx.append_history(
                        [message.UserMessage(parts=[message.TextPart(text=EMPTY_RESPONSE_CONTINUATION_PROMPT)])]
                    )
                    continue
                if step is not None and step.continue_agent:
                    if ctx.inject_follow_up is not None:
                        async for event in ctx.inject_follow_up():
                            if isinstance(event, events.UserMessageEvent):
                                injected_input = True
                            yield event
                    if injected_input:
                        empty_response_retries = 0
                        continue
                break
            empty_response_retries = 0

        file_change_summary = _build_task_file_change_summary(file_change_baseline, session_ctx.file_change_summary)

        # Finalize metadata
        task_duration_s = time.perf_counter() - self._started_at
        accumulated = metadata_accumulator.finalize(task_duration_s)

        is_partial_metadata = length_budget_exhausted or (step is not None and not step.continue_agent)
        accumulated.is_partial = is_partial_metadata
        yield events.TaskMetadataEvent(
            metadata=accumulated, session_id=session_ctx.session_id, is_partial=is_partial_metadata
        )
        session_ctx.append_history([accumulated])

        if file_change_summary is not None:
            yield events.TaskFileChangeSummaryEvent(summary=file_change_summary, session_id=session_ctx.session_id)
            session_ctx.append_history([file_change_summary])

        if length_budget_exhausted:
            yield events.ErrorEvent(
                error_message=_PARTIAL_OUTPUT_NOTICE, can_retry=False, session_id=session_ctx.session_id
            )
            return

        task_result = "".join(length_segments) + (step.task_result if step is not None else "")

        yield events.TaskFinishEvent(
            session_id=session_ctx.session_id,
            task_result=task_result,
        )


def _build_tool_registry(tool_schemas: list[llm_param.ToolSchema]) -> dict[str, type[ToolABC]]:
    available_tool_names = {tool.name for tool in tool_schemas}
    return {name: tool_class for name, tool_class in get_registry().items() if name in available_tool_names}


def _lower_reasoning_effort(effort: str | None) -> Literal["high", "medium"] | None:
    if effort in {"ultra", "max", "xhigh"}:
        return "high"
    if effort == "high":
        return "medium"
    return None


def _retry_delay_seconds(attempt: int) -> float:
    """Compute exponential backoff delay for the given attempt count."""
    capped_attempt = max(1, attempt)
    delay = INITIAL_RETRY_DELAY_S * (2 ** (capped_attempt - 1))
    return min(delay, MAX_RETRY_DELAY_S) * random.uniform(0.9, 1.0)


def _retry_notice(headline: str, error_message: str | None, session_id: str) -> events.ErrorEvent:
    """Build the retryable error event shown before waiting out a backoff."""
    full_message = f"{headline} - {error_message}" if error_message else headline
    return events.ErrorEvent(error_message=full_message, can_retry=True, session_id=session_id)
