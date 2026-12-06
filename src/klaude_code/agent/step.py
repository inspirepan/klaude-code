from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from klaude_code.agent.connectivity import is_connectivity_error
from klaude_code.agent.handoff import HandoffManager
from klaude_code.agent.suspend import SuspendDetector, suspend_notice
from klaude_code.const import (
    RETRY_PRESERVE_PARTIAL_MESSAGE,
)
from klaude_code.control.event_bus import current_operation_id
from klaude_code.prompts.messages import build_stream_error_continuation_prompt
from klaude_code.tool import ToolABC
from klaude_code.tool.core.context import ToolContext

if TYPE_CHECKING:
    from klaude_code.agent.cache_break_detection import CacheTracker
    from klaude_code.agent.task import SessionContext

from klaude_code.llm import LLMClientABC
from klaude_code.llm.client import LLMStreamABC
from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import events, llm_param, message
from klaude_code.tool.core.runner import (
    ToolCallRequest,
    ToolExecutionCallStarted,
    ToolExecutionLongRunning,
    ToolExecutionOutputDelta,
    ToolExecutionResult,
    ToolExecutionTodoChange,
    ToolExecutor,
    ToolExecutorEvent,
)


class StepError(Exception):
    """Raised when a step fails and should be retried."""

    def __init__(self, error: message.StreamErrorItem | str) -> None:
        self.stream_error = (
            error if isinstance(error, message.StreamErrorItem) else message.StreamErrorItem(error=error)
        )
        super().__init__(self.stream_error.error)


# The only history types that go on the wire. Everything else in the active
# list is a sidecar (LLMRequestEntry, InterruptEntry, CacheHitRateEntry, ...)
# and must never reach the model. Named so tests can assert against the real
# filter rather than a copy of it.
LLM_INPUT_MESSAGE_TYPES: tuple[type[message.Message], ...] = (
    message.SystemMessage,
    message.DeveloperMessage,
    message.UserMessage,
    message.AssistantMessage,
    message.ToolResultMessage,
)


@dataclass
class StepExecutionContext:
    """Execution context required to run a single step."""

    session_ctx: SessionContext
    llm_client: LLMClientABC
    system_prompt: str | None
    tools: list[llm_param.ToolSchema]
    tool_registry: dict[str, type[ToolABC]]
    handoff_manager: HandoffManager | None = None
    cache_tracker: CacheTracker | None = None
    reasoning_effort_override: Literal["high", "medium"] | None = None
    request_history: list[message.HistoryEvent] | None = None
    max_tokens: int | None = None
    on_llm_request: Callable[[LLMClientABC, llm_param.LLMCallParameter], None] | None = None
    steering_event: asyncio.Event | None = None


@dataclass
class StepResult:
    """Aggregated state produced while executing a step."""

    assistant_message: message.AssistantMessage | None
    tool_calls: list[ToolCallRequest]
    stream_error: message.StreamErrorItem | None
    continue_agent: bool = field(default=True)


def _explain_suspend(
    stream_error: message.StreamErrorItem, detector: SuspendDetector, *, partial_output: bool
) -> message.StreamErrorItem:
    """Name the OS suspend as the cause when a transport failure spans one.

    A connection that dies while the machine sleeps surfaces after wake as a
    bare httpx/SDK transport error. The raw error stays in the text so the
    retry policy still classifies it as a connectivity failure.
    """
    if not detector.suspended() or not is_connectivity_error(stream_error):
        return stream_error
    notice = suspend_notice(detector.suspended_seconds(), partial_output=partial_output)
    return stream_error.model_copy(update={"error": f"{notice} {stream_error.error}"})


def build_events_from_tool_executor_event(session_id: str, event: ToolExecutorEvent) -> list[events.Event]:
    """Translate internal tool executor events into public protocol events."""

    ui_events: list[events.Event] = []

    match event:
        case ToolExecutionCallStarted(tool_call=tool_call):
            ui_events.append(
                events.ToolCallEvent(
                    session_id=session_id,
                    response_id=tool_call.response_id,
                    tool_call_id=tool_call.call_id,
                    tool_name=tool_call.tool_name,
                    arguments=tool_call.arguments_json,
                    tool_batch_id=event.tool_batch_id,
                    tool_batch_index=event.tool_batch_index,
                    tool_batch_size=event.tool_batch_size,
                )
            )
        case ToolExecutionResult(tool_call=tool_call, tool_result=tool_result, is_last_in_step=is_last_in_step):
            ui_events.append(
                events.ToolResultEvent(
                    session_id=session_id,
                    response_id=tool_call.response_id,
                    tool_call_id=tool_call.call_id,
                    tool_name=tool_call.tool_name,
                    result=tool_result.output_text,
                    ui_extra=tool_result.ui_extra,
                    status=tool_result.status,
                    task_metadata=tool_result.task_metadata,
                    is_last_in_step=is_last_in_step,
                )
            )
        case ToolExecutionOutputDelta(tool_call=tool_call, content=content):
            ui_events.append(
                events.ToolOutputDeltaEvent(
                    session_id=session_id,
                    response_id=tool_call.response_id,
                    tool_call_id=tool_call.call_id,
                    tool_name=tool_call.tool_name,
                    content=content,
                )
            )
        case ToolExecutionLongRunning(tool_call=tool_call, elapsed_seconds=elapsed_seconds):
            ui_events.append(
                events.ToolLongRunningEvent(
                    session_id=session_id,
                    response_id=tool_call.response_id,
                    tool_call_id=tool_call.call_id,
                    tool_name=tool_call.tool_name,
                    elapsed_seconds=elapsed_seconds,
                )
            )
        case ToolExecutionTodoChange(todos=todos):
            ui_events.append(
                events.TodoChangeEvent(
                    session_id=session_id,
                    todos=todos,
                )
            )

    return ui_events


class StepExecutor:
    """Executes a single model step including tool calls.

    Manages the lifecycle of tool execution and tool context internally.
    Raises StepError on failure.
    """

    def __init__(self, context: StepExecutionContext) -> None:
        self._context = context
        self._tool_executor: ToolExecutor | None = None
        self._step_result: StepResult | None = None
        self._llm_stream: LLMStreamABC | None = None
        self._accumulated_assistant_text: list[str] = []
        self._visible_output_started = False
        self._received_reasoning = False
        self._preserved_partial_output = False

    @property
    def should_show_interrupt_notice(self) -> bool:
        return self._visible_output_started

    @property
    def preserved_partial_output(self) -> bool:
        """True when the failed step appended its partial output to history.

        Each such retry costs one more copy of the partial answer in the prompt,
        so the retry policy keeps those attempts on the bounded budget.
        """
        return self._preserved_partial_output

    @property
    def task_finished(self) -> bool:
        """Check if this step indicates the task should end."""
        if self._step_result is None:
            return True
        if not self._step_result.continue_agent:
            return True
        am = self._step_result.assistant_message
        if am is not None and am.stop_reason == "aborted":
            return False
        if am is not None and am.end_turn is False:
            return False
        return not self._step_result.tool_calls

    @property
    def task_result(self) -> str:
        """Get the task result from this step."""
        if self._step_result is not None and self._step_result.assistant_message is not None:
            assistant_message = self._step_result.assistant_message
            return message.join_text_parts(assistant_message.parts)
        return ""

    @property
    def continue_agent(self) -> bool:
        if self._step_result is None:
            return True
        return self._step_result.continue_agent

    @property
    def reached_output_limit(self) -> bool:
        return bool(
            self._step_result
            and self._step_result.assistant_message
            and self._step_result.assistant_message.stop_reason == "length"
        )

    @property
    def reasoning_only(self) -> bool:
        return self._received_reasoning and not self._visible_output_started

    def on_interrupt(self) -> list[events.Event]:
        """Handle an interrupt by persisting partial output and finalizing running tools.

        This method emits best-effort UI/history events, but it does not cancel
        the outer asyncio task.
        """
        ui_events: list[events.Event] = []
        if self._tool_executor is not None:
            for exec_event in self._tool_executor.on_interrupt():
                for ui_event in build_events_from_tool_executor_event(self._context.session_ctx.session_id, exec_event):
                    ui_events.append(ui_event)
            self._tool_executor = None
        if self._llm_stream is not None:
            self._persist_partial_message_on_interrupt()
        return ui_events

    async def run(self) -> AsyncGenerator[events.Event]:
        """Execute the step, yielding events as they occur.

        Raises:
            StepError: If the step fails (stream error or non-completed status).
        """
        ctx = self._context
        session_ctx = ctx.session_ctx

        yield events.StepStartEvent(session_id=session_ctx.session_id)

        self._step_result = StepResult(
            assistant_message=None,
            tool_calls=[],
            stream_error=None,
        )

        suspend_detector = SuspendDetector()
        async for event in self._consume_llm_stream(self._step_result):
            yield event

        if self._step_result.stream_error is not None:
            self._step_result.stream_error = _explain_suspend(
                self._step_result.stream_error, suspend_detector, partial_output=self._visible_output_started
            )
            # Save stream error and partial output for retry continuation.
            session_ctx.append_history([self._step_result.stream_error])
            if RETRY_PRESERVE_PARTIAL_MESSAGE:
                partial_message = self._step_result.assistant_message
                partial_text = self._partial_text(partial_message)
                if partial_text:
                    continuation_prompt = build_stream_error_continuation_prompt(partial_text)
                    session_ctx.append_history(
                        [message.UserMessage(parts=[message.TextPart(text=continuation_prompt)])]
                    )
                    self._preserved_partial_output = True
            yield events.StepEndEvent(session_id=session_ctx.session_id)
            raise StepError(self._step_result.stream_error)

        if self.reached_output_limit:
            for ui_event in self._record_truncated_output(self._step_result):
                yield ui_event
        elif (
            self._step_result.assistant_message is not None
            and self._step_result.assistant_message.stop_reason == "aborted"
        ):
            # Server accepted a mid-stream response.interrupt (discard_partial_items):
            # only persist retained server items, skip tool execution, and hand off to pending-input injection.
            if self._step_result.assistant_message.parts:
                self._append_success_history(self._step_result)
        else:
            self._append_success_history(self._step_result)
            if self._step_result.tool_calls:
                async for ui_event in self._run_tool_executor(self._step_result.tool_calls):
                    yield ui_event

        yield events.StepEndEvent(session_id=session_ctx.session_id)

    async def _consume_llm_stream(self, step_result: StepResult) -> AsyncGenerator[events.Event]:
        """Stream events from LLM and update step_result in place."""

        ctx = self._context
        session_ctx = ctx.session_ctx
        thinking_active = False
        thinking_started_at: float | None = None
        thinking_duration_s = 0.0
        assistant_text_active = False
        response_id: str | None = None

        def _finish_thinking_segment() -> float | None:
            nonlocal thinking_started_at, thinking_duration_s
            if thinking_started_at is None:
                return None
            duration_s = max(0.0, time.monotonic() - thinking_started_at)
            thinking_started_at = None
            thinking_duration_s += duration_s
            return duration_s

        def _persist_thinking_duration(msg: message.AssistantMessage) -> None:
            if thinking_duration_s <= 0:
                return
            for part in msg.parts:
                if isinstance(part, message.ThinkingTextPart):
                    part.duration_s = thinking_duration_s
                    return

        history = ctx.request_history if ctx.request_history is not None else session_ctx.get_conversation_history()
        messages = [item for item in history if isinstance(item, LLM_INPUT_MESSAGE_TYPES)]
        call_param = llm_param.LLMCallParameter(
            input=messages,
            system=ctx.system_prompt,
            tools=ctx.tools,
            max_tokens=ctx.max_tokens,
            session_id=session_ctx.session_id,
            prompt_cache_key=session_ctx.prompt_cache_key,
        )
        if ctx.reasoning_effort_override is not None:
            thinking = ctx.llm_client.get_llm_config().thinking or llm_param.Thinking()
            call_param.thinking = thinking.model_copy(update={"reasoning_effort": ctx.reasoning_effort_override})
            call_param.effort = ctx.reasoning_effort_override

        if ctx.cache_tracker is not None:
            ctx.cache_tracker.record_pre_call_state(ctx.system_prompt, ctx.tools, ctx.llm_client.model_name, messages)
        if ctx.on_llm_request is not None:
            ctx.on_llm_request(ctx.llm_client, call_param)
        self._llm_stream = await ctx.llm_client.call(call_param)
        try:
            if ctx.cache_tracker is not None:
                ctx.cache_tracker.record_request_image_hashes(self._llm_stream.request_image_hashes)
            stream_iter = self._llm_stream.__aiter__()
            can_interrupt = ctx.steering_event is not None and self._llm_stream.supports_mid_stream_interrupt
            interrupt_sent = False
            while True:
                try:
                    if can_interrupt and not interrupt_sent and ctx.steering_event is not None:
                        if ctx.steering_event.is_set():
                            interrupt_sent = await self._llm_stream.request_interrupt()
                            delta = await anext(stream_iter)
                        else:
                            next_task = asyncio.create_task(anext(stream_iter))
                            steer_task = asyncio.create_task(ctx.steering_event.wait())
                            try:
                                done, _pending = await asyncio.wait(
                                    {next_task, steer_task}, return_when=asyncio.FIRST_COMPLETED
                                )
                                if steer_task in done and next_task not in done:
                                    interrupt_sent = await self._llm_stream.request_interrupt()
                                    delta = await next_task
                                else:
                                    steer_task.cancel()
                                    delta = next_task.result()
                            except BaseException:
                                next_task.cancel()
                                steer_task.cancel()
                                raise
                    else:
                        delta = await anext(stream_iter)
                except StopAsyncIteration:
                    break

                log_debug(
                    f"[{delta.__class__.__name__}]",
                    delta.model_dump_json(exclude_none=True),
                    debug_type=DebugType.RESPONSE,
                )
                match delta:
                    case message.ThinkingTextDelta() as delta:
                        self._received_reasoning |= bool(delta.content.strip())
                        response_id = delta.response_id
                        if not thinking_active:
                            thinking_active = True
                            thinking_started_at = time.monotonic()
                            yield events.ThinkingStartEvent(
                                response_id=delta.response_id,
                                session_id=session_ctx.session_id,
                            )
                        yield events.ThinkingDeltaEvent(
                            content=delta.content,
                            response_id=delta.response_id,
                            session_id=session_ctx.session_id,
                        )
                    case message.AssistantTextDelta() as delta:
                        response_id = delta.response_id
                        if delta.content:
                            self._accumulated_assistant_text.append(delta.content)
                            self._visible_output_started = True
                        if thinking_active:
                            thinking_active = False
                            yield events.ThinkingEndEvent(
                                response_id=delta.response_id,
                                session_id=session_ctx.session_id,
                                duration_s=_finish_thinking_segment(),
                            )
                        if not assistant_text_active:
                            assistant_text_active = True
                            yield events.AssistantTextStartEvent(
                                response_id=delta.response_id,
                                session_id=session_ctx.session_id,
                            )
                        yield events.AssistantTextDeltaEvent(
                            content=delta.content,
                            response_id=delta.response_id,
                            session_id=session_ctx.session_id,
                        )
                    case message.AssistantMessage() as msg:
                        self._received_reasoning |= bool(msg.usage and msg.usage.reasoning_tokens) or any(
                            (isinstance(part, message.ThinkingTextPart) and bool(part.text))
                            or isinstance(part, message.ThinkingSignaturePart)
                            for part in msg.parts
                        )
                        if any(
                            (isinstance(part, message.TextPart) and bool(part.text))
                            or isinstance(part, message.ToolCallPart)
                            for part in msg.parts
                        ):
                            self._visible_output_started = True
                        if thinking_active:
                            thinking_active = False
                            yield events.ThinkingEndEvent(
                                response_id=msg.response_id,
                                session_id=session_ctx.session_id,
                                duration_s=_finish_thinking_segment(),
                            )
                        if assistant_text_active:
                            assistant_text_active = False
                            yield events.AssistantTextEndEvent(
                                response_id=msg.response_id,
                                session_id=session_ctx.session_id,
                                stop_reason=msg.stop_reason,
                            )
                        _persist_thinking_duration(msg)
                        step_result.assistant_message = msg
                        for part in msg.parts:
                            if isinstance(part, message.ToolCallPart):
                                step_result.tool_calls.append(
                                    ToolCallRequest(
                                        response_id=msg.response_id,
                                        call_id=part.call_id,
                                        tool_name=part.tool_name,
                                        arguments_json=part.arguments_json,
                                    )
                                )
                        if msg.stop_reason not in {"aborted", "error"}:
                            thinking_text = "".join(
                                part.text for part in msg.parts if isinstance(part, message.ThinkingTextPart)
                            )
                            yield events.ResponseCompleteEvent(
                                content=message.join_text_parts(msg.parts),
                                response_id=msg.response_id,
                                session_id=session_ctx.session_id,
                                thinking_text=thinking_text or None,
                            )
                        if msg.stop_reason == "aborted":
                            yield events.InterruptEvent(
                                session_id=session_ctx.session_id,
                                show_notice=self.should_show_interrupt_notice,
                            )
                        # Skip usage emission for error steps: the stream aborted before
                        # the provider sent final usage, so counts are often all-zero and
                        # would trigger a false prompt-cache-break alert (and skew hit rate).
                        if msg.usage and msg.stop_reason != "error":
                            metadata = msg.usage
                            if metadata.response_id is None:
                                metadata.response_id = msg.response_id
                            if not metadata.model_name:
                                metadata.model_name = ctx.llm_client.model_name
                            if metadata.provider is None:
                                metadata.provider = ctx.llm_client.get_llm_config().provider_name or None
                            yield events.UsageEvent(
                                session_id=session_ctx.session_id,
                                usage=metadata,
                            )
                    case message.StreamErrorItem() as msg:
                        log_debug(msg.error, debug_type=DebugType.LLM_STREAM)
                        self._received_reasoning |= msg.had_reasoning
                        if self._received_reasoning and not msg.had_reasoning:
                            msg = msg.model_copy(update={"had_reasoning": True})
                        step_result.stream_error = msg
                        if thinking_active:
                            thinking_active = False
                            yield events.ThinkingEndEvent(
                                response_id=response_id,
                                session_id=session_ctx.session_id,
                                duration_s=_finish_thinking_segment(),
                            )
                        if assistant_text_active:
                            assistant_text_active = False
                            yield events.AssistantTextEndEvent(
                                response_id=response_id, session_id=session_ctx.session_id, stop_reason="error"
                            )
                    case message.ToolCallStartDelta() as msg:
                        self._visible_output_started = True
                        if thinking_active:
                            thinking_active = False
                            yield events.ThinkingEndEvent(
                                response_id=msg.response_id,
                                session_id=session_ctx.session_id,
                                duration_s=_finish_thinking_segment(),
                            )
                        if assistant_text_active:
                            assistant_text_active = False
                            yield events.AssistantTextEndEvent(
                                response_id=msg.response_id,
                                session_id=session_ctx.session_id,
                            )
                        yield events.ToolCallStartEvent(
                            session_id=session_ctx.session_id,
                            response_id=msg.response_id,
                            tool_call_id=msg.call_id,
                            tool_name=msg.name,
                        )
                    case _:
                        continue
        finally:
            self._llm_stream = None

    def _append_success_history(self, step_result: StepResult) -> None:
        """Persist successful step artifacts to conversation history."""
        session_ctx = self._context.session_ctx
        if step_result.assistant_message:
            session_ctx.append_history([step_result.assistant_message])

    def _record_truncated_output(self, step_result: StepResult) -> list[events.Event]:
        assistant_message = step_result.assistant_message
        assert assistant_message is not None
        session_ctx = self._context.session_ctx
        if self.reasoning_only or not assistant_message.parts:
            return []

        parts: list[message.Part] = []
        for part in assistant_message.parts:
            if isinstance(part, message.ToolCallPart):
                if not part.call_id:
                    continue
                try:
                    valid_arguments = isinstance(json.loads(part.arguments_json), dict)
                except json.JSONDecodeError:
                    valid_arguments = False
                if not valid_arguments:
                    part = part.model_copy(update={"arguments_json": "{}"})
            parts.append(part)
        if not parts:
            return []
        assistant_message = assistant_message.model_copy(update={"parts": parts})
        calls = {call.call_id: call for call in step_result.tool_calls if call.call_id}
        results = [
            message.ToolResultMessage(
                response_id=call.response_id,
                call_id=call.call_id,
                tool_name=call.tool_name,
                status="error",
                output_text="The output token limit truncated this tool call. Re-emit the complete tool call.",
            )
            for call in calls.values()
        ]
        session_ctx.append_history([assistant_message, *results])
        ui_events: list[events.Event] = []
        for index, (call, result) in enumerate(zip(calls.values(), results, strict=True), start=1):
            ui_events.extend(
                build_events_from_tool_executor_event(
                    session_ctx.session_id,
                    ToolExecutionResult(tool_call=call, tool_result=result, is_last_in_step=index == len(results)),
                )
            )
        return ui_events

    async def _run_tool_executor(self, tool_calls: list[ToolCallRequest]) -> AsyncGenerator[events.Event]:
        """Run tools for the step and translate executor events to UI events."""

        ctx = self._context
        session_ctx = ctx.session_ctx
        tool_context = ToolContext(
            file_tracker=session_ctx.file_tracker,
            todo_context=session_ctx.todo_context,
            session_id=session_ctx.session_id,
            work_dir=session_ctx.work_dir,
            file_change_summary=session_ctx.file_change_summary,
            run_subtask=session_ctx.run_subtask,
            handoff_manager=ctx.handoff_manager,
            request_user_interaction=session_ctx.request_user_interaction,
            shell_task_manager=session_ctx.shell_task_manager,
            task_control=session_ctx.task_control,
            peer_control=session_ctx.peer_control,
            pending_input_activity=session_ctx.pending_input_activity,
            operation_id=current_operation_id(),
        )

        executor = ToolExecutor(
            context=tool_context,
            registry=ctx.tool_registry,
            append_history=session_ctx.append_history,
            repeat_state=session_ctx.read_repeat_state,
        )
        self._tool_executor = executor
        try:
            async for exec_event in executor.run_tools(tool_calls):
                if (
                    isinstance(exec_event, ToolExecutionResult)
                    and not exec_event.tool_result.continue_agent
                    and self._step_result is not None
                ):
                    self._step_result.continue_agent = False
                for ui_event in build_events_from_tool_executor_event(session_ctx.session_id, exec_event):
                    yield ui_event
        finally:
            self._tool_executor = None

    def _partial_text(self, partial_message: message.AssistantMessage | None) -> str:
        if partial_message is not None:
            text = message.join_text_parts(partial_message.parts).strip()
            if text:
                return text
        return "".join(self._accumulated_assistant_text).strip()

    def _persist_partial_message_on_interrupt(self) -> None:
        """Persist visible interrupted output without reasoning or tool calls."""
        llm_stream = self._llm_stream
        if llm_stream is None:
            return
        partial_message = llm_stream.get_partial_message()
        partial_text = self._partial_text(partial_message)
        if not partial_text:
            return
        if partial_message is None:
            partial_message = message.AssistantMessage(parts=[], stop_reason="aborted")
        partial_message = partial_message.model_copy(
            update={
                "parts": [message.TextPart(text=partial_text)],
                "usage": None,
                "stop_reason": "aborted",
            }
        )
        self._context.session_ctx.append_history([partial_message])
