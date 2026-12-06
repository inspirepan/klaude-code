"""Shared stream processing utilities for Chat Completions streaming.

This module provides reusable primitives for OpenAI-compatible providers:

- ``StreamStateManager``: accumulates assistant parts in stream order.
- ``ChatReasoningParser``: extracts plain-text and structured reasoning deltas.
- ``OpenAILLMStream`` & ``request_chat_completions``: Chat Completions streaming entry points.
"""

from __future__ import annotations

import re
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from typing import Any, cast

import httpx
import openai
import openai.types
import pydantic
from openai import AsyncStream
from openai.types.chat import ChatCompletionChunk
from openai.types.chat.completion_create_params import CompletionCreateParamsStreaming

from klaude_code.llm.client import LLMStreamABC
from klaude_code.llm.stream import (
    ManagedLLMStream,
    StreamProgress,
    append_text_part,
    append_thinking_text_part,
    build_partial_message,
    build_partial_parts,
    error_llm_stream,
    provider_exception_item,
)
from klaude_code.llm.usage import MetadataTracker, convert_usage
from klaude_code.log import DebugType, debug_json, log, log_debug
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.models import StopReason


def normalize_tool_name(name: str) -> str:
    """Normalize tool name from Gemini-3 format.

    Gemini-3 sometimes returns tool names in format like 'tool_Edit_mUoY2p3W3r3z8uO5P2nZ'.
    This function extracts the actual tool name (e.g., 'Edit').
    """
    match = re.match(r"^tool_([A-Za-z]+)_[A-Za-z0-9]+$", name)
    if match:
        normalized = match.group(1)
        log_debug(f"Gemini-3 tool name normalized: {name} -> {normalized}")
        return normalized
    return name


class StreamStateManager:
    """Manages streaming state and accumulates parts in stream order.

    The persisted AssistantMessage is built directly from ``assistant_parts``.
    ``get_partial_message()`` returns a best-effort message on cancellation.
    """

    def __init__(
        self,
        param_model: str,
        response_id: str | None = None,
    ):
        self.param_model = param_model
        self.response_id = response_id
        self.assistant_parts: list[message.Part] = []
        self._tool_part_index_by_tc_index: dict[int, int] = {}
        self._emitted_tool_start_indices: set[int] = set()
        self.stop_reason: StopReason | None = None

    def set_response_id(self, response_id: str) -> None:
        """Set the response ID once received from the stream."""
        self.response_id = response_id

    def append_thinking_text(
        self,
        text: str,
        *,
        reasoning_field: str | None = None,
        reasoning_format: str | None = None,
        reasoning_id: str | None = None,
    ) -> None:
        """Append thinking text, merging with the previous ThinkingTextPart when possible."""
        append_thinking_text_part(
            self.assistant_parts,
            text,
            model_id=self.param_model,
            reasoning_field=reasoning_field,
            reasoning_format=reasoning_format,
            reasoning_id=reasoning_id,
        )

    def append_text(self, text: str) -> None:
        """Append assistant text, merging with the previous TextPart when possible."""
        append_text_part(self.assistant_parts, text)

    def upsert_tool_call(self, *, tc_index: int, call_id: str | None, name: str | None, arguments: str | None) -> None:
        """Insert a ToolCallPart at first sight and keep updating its fields.

        Chat Completions streams tool call fields incrementally (name/id first,
        then argument fragments). We keep the ToolCallPart in-place to preserve
        stream order in the persisted AssistantMessage.
        """

        part_index = self._tool_part_index_by_tc_index.get(tc_index)
        if part_index is None:
            tool_part = message.ToolCallPart(
                call_id=call_id or "",
                tool_name=normalize_tool_name(name or ""),
                arguments_json=arguments or "",
            )
            self.assistant_parts.append(tool_part)
            self._tool_part_index_by_tc_index[tc_index] = len(self.assistant_parts) - 1
            return

        existing = self.assistant_parts[part_index]
        if not isinstance(existing, message.ToolCallPart):
            return

        if call_id and not existing.call_id:
            existing.call_id = call_id
        if name and not existing.tool_name:
            existing.tool_name = normalize_tool_name(name)
        if arguments:
            existing.arguments_json += arguments

    def take_tool_call_start(self, tc_index: int) -> message.ToolCallStartDelta | None:
        """Return the tool start once both its provider ID and name are known."""
        if tc_index in self._emitted_tool_start_indices:
            return None
        part_index = self._tool_part_index_by_tc_index.get(tc_index)
        if part_index is None:
            return None
        part = self.assistant_parts[part_index]
        if not isinstance(part, message.ToolCallPart) or not part.call_id or not part.tool_name:
            return None
        self._emitted_tool_start_indices.add(tc_index)
        return message.ToolCallStartDelta(
            response_id=self.response_id,
            call_id=part.call_id,
            name=part.tool_name,
        )

    def get_partial_parts(self) -> list[message.Part]:
        """Get accumulated parts for error/interrupt recovery, excluding tool calls and thinking."""
        return build_partial_parts(self.assistant_parts)

    def get_partial_message(self) -> message.AssistantMessage | None:
        """Build a partial AssistantMessage from accumulated state.

        Filters out tool calls and degrades thinking content for safety.
        Returns None if no content has been accumulated.
        """
        return build_partial_message(self.assistant_parts, response_id=self.response_id)


@dataclass(slots=True)
class ReasoningDeltaResult:
    """Result of processing a single provider delta for reasoning signals."""

    handled: bool
    outputs: list[str | message.Part]
    reasoning_field: str | None = (
        None  # Original field name: reasoning_content, reasoning, reasoning_text, reasoning_details
    )
    reasoning_format: str | None = None  # e.g. "MiniMax-response-v1"
    reasoning_id: str | None = None


class ReasoningDetail(pydantic.BaseModel):
    """Structured reasoning detail used by OpenRouter and MiniMax (reasoning_details array)."""

    type: str
    format: str | None = None
    index: int = 0
    id: str | None = None
    data: str | None = None  # OpenAI's encrypted content
    summary: str | None = None
    text: str | None = None
    signature: str | None = None  # Claude's signature


REASONING_FIELDS = ("reasoning_content", "reasoning", "reasoning_text")


class ChatReasoningParser:
    """Extracts structured ``reasoning_details`` and optional plain-text reasoning fields."""

    def __init__(
        self,
        *,
        param_model: str,
        allow_plaintext_fallback: bool = True,
    ) -> None:
        self._param_model = param_model
        self._allow_plaintext_fallback = allow_plaintext_fallback
        self._reasoning_field: str | None = None
        self._has_details: bool = False

    def on_delta(self, delta: object) -> ReasoningDeltaResult:
        reasoning_details = getattr(delta, "reasoning_details", None)
        if reasoning_details:
            self._has_details = True
            outputs: list[str | message.Part] = []
            fmt: str | None = None
            rid: str | None = None
            for item in reasoning_details:
                try:
                    detail = ReasoningDetail.model_validate(item)
                    if detail.format:
                        fmt = detail.format
                    if detail.id:
                        rid = detail.id
                    if detail.text:
                        outputs.append(detail.text)
                    if detail.summary:
                        outputs.append(detail.summary)
                    if detail.type == "reasoning.encrypted" and detail.data:
                        outputs.append(
                            message.ThinkingSignaturePart(
                                id=detail.id,
                                signature=detail.data,
                                format=detail.format,
                                model_id=self._param_model,
                            )
                        )
                    elif detail.signature:
                        outputs.append(
                            message.ThinkingSignaturePart(
                                id=detail.id,
                                signature=detail.signature,
                                format=detail.format,
                                model_id=self._param_model,
                            )
                        )
                except pydantic.ValidationError as e:
                    if not self._allow_plaintext_fallback:
                        log("reasoning_details error", str(e))
                    log_debug("reasoning_details parse error", str(e), debug_type=DebugType.LLM_STREAM)
            return ReasoningDeltaResult(
                handled=True,
                outputs=outputs,
                reasoning_field="reasoning_details" if self._allow_plaintext_fallback else None,
                reasoning_format=fmt,
                reasoning_id=rid if self._allow_plaintext_fallback else None,
            )

        if not self._allow_plaintext_fallback or self._has_details:
            return ReasoningDeltaResult(handled=False, outputs=[])

        for field_name in REASONING_FIELDS:
            content = getattr(delta, field_name, None)
            if content:
                if self._reasoning_field is None:
                    self._reasoning_field = field_name
                return ReasoningDeltaResult(
                    handled=True,
                    outputs=[str(content)],
                    reasoning_field=self._reasoning_field,
                )
        return ReasoningDeltaResult(handled=False, outputs=[])


def _map_finish_reason(reason: str) -> StopReason | None:
    mapping: dict[str, StopReason] = {
        "stop": "stop",
        "length": "length",
        "tool_calls": "tool_use",
        "content_filter": "error",
        "error": "error",
        "cancelled": "aborted",
    }
    return mapping.get(reason)


async def parse_chat_completions_stream(
    stream: AsyncStream[ChatCompletionChunk],
    *,
    state: StreamStateManager,
    param: llm_param.LLMCallParameter,
    metadata_tracker: MetadataTracker,
    reasoning_handler: ChatReasoningParser,
    on_event: Callable[[object], None] | None = None,
    provider_prefix: str = "",
    read_timeout: float | None = None,
) -> AsyncGenerator[message.LLMStreamItem]:
    """Parse OpenAI Chat Completions stream into stream items.

    This is shared by OpenAI-compatible and OpenRouter clients.
    The state parameter allows external access to accumulated content
    for cancellation scenarios.
    """

    progress = StreamProgress[ChatCompletionChunk](read_timeout)
    terminal_received = False
    try:
        async with progress.events(stream) as stream_events:
            async for event in stream_events:
                if on_event is not None:
                    on_event(event)

                event_id = getattr(event, "id", None)
                if not state.response_id and event_id:
                    state.set_response_id(str(event_id))

                if (event_usage := getattr(event, "usage", None)) is not None:
                    metadata_tracker.set_usage(convert_usage(event_usage, param.context_limit, param.max_tokens))
                if event_model := getattr(event, "model", None):
                    metadata_tracker.set_model_name(str(event_model))
                if provider := getattr(event, "provider", None):
                    metadata_tracker.set_provider(f"{provider_prefix}{provider}")

                choices = cast(Any, getattr(event, "choices", None))
                if not choices:
                    continue

                # Support Moonshot Kimi K2's usage field in choice
                choice0 = choices[0]
                if choice_usage := getattr(choice0, "usage", None):
                    try:
                        usage = openai.types.CompletionUsage.model_validate(choice_usage)
                        metadata_tracker.set_usage(convert_usage(usage, param.context_limit, param.max_tokens))
                    except pydantic.ValidationError:
                        pass

                finish_reason = getattr(choice0, "finish_reason", None)
                if isinstance(finish_reason, str) and finish_reason.strip():
                    terminal_received = True
                    state.stop_reason = _map_finish_reason(finish_reason)
                    progress.mark()

                delta = cast(Any, getattr(choice0, "delta", None))
                if delta is None:
                    continue

                # Reasoning
                reasoning_result = reasoning_handler.on_delta(delta)
                if reasoning_result.handled:
                    for output in reasoning_result.outputs:
                        if isinstance(output, str):
                            if not output:
                                continue
                            progress.mark()
                            metadata_tracker.record_token()
                            state.append_thinking_text(
                                output,
                                reasoning_field=reasoning_result.reasoning_field,
                                reasoning_format=reasoning_result.reasoning_format,
                                reasoning_id=reasoning_result.reasoning_id,
                            )
                            yield message.ThinkingTextDelta(content=output, response_id=state.response_id)
                        else:
                            progress.mark()
                            state.assistant_parts.append(output)

                content_str = str(content) if (content := getattr(delta, "content", None)) is not None else ""

                if content_str and (
                    (state.assistant_parts and isinstance(state.assistant_parts[-1], message.TextPart))
                    or content_str.strip()
                ):
                    metadata_tracker.record_token()
                    progress.mark()
                    state.append_text(content_str)
                    yield message.AssistantTextDelta(
                        content=content_str,
                        response_id=state.response_id,
                    )

                # Tool
                if (tool_calls := getattr(delta, "tool_calls", None)) and len(tool_calls) > 0:
                    metadata_tracker.record_token()
                    for tc in tool_calls:
                        tc_index = getattr(tc, "index", None)
                        if not isinstance(tc_index, int):
                            continue
                        fn = getattr(tc, "function", None)
                        fn_name = getattr(fn, "name", None) if fn is not None else None
                        fn_args = getattr(fn, "arguments", None) if fn is not None else None
                        tc_id = getattr(tc, "id", None)

                        if not any((tc_id, fn_name, fn_args)):
                            continue
                        progress.mark()
                        state.upsert_tool_call(
                            tc_index=tc_index,
                            call_id=str(tc_id) if isinstance(tc_id, str) else None,
                            name=str(fn_name) if isinstance(fn_name, str) else None,
                            arguments=str(fn_args) if isinstance(fn_args, str) else None,
                        )
                        if tool_start := state.take_tool_call_start(tc_index):
                            yield tool_start
    except (openai.OpenAIError, httpx.HTTPError, OSError) as e:
        if not terminal_received:
            yield provider_exception_item(e, state.assistant_parts)
            state.stop_reason = "error"

    if not terminal_received and state.stop_reason != "error":
        yield message.StreamErrorItem(
            error="Chat Completions stream ended before finish_reason",
            error_kind="premature_eof",
            retryable=True,
            had_reasoning=any(isinstance(part, message.ThinkingTextPart) for part in state.assistant_parts),
        )
        return

    # On error, use partial parts (excluding incomplete tool calls) for potential prefill on retry
    parts = state.get_partial_parts() if state.stop_reason == "error" else list(state.assistant_parts)
    if parts:
        metadata_tracker.record_token()
    metadata_tracker.set_response_id(state.response_id)
    metadata = metadata_tracker.finalize()
    yield message.AssistantMessage(
        parts=parts,
        response_id=state.response_id,
        usage=metadata,
        stop_reason=state.stop_reason,
    )


class OpenAILLMStream(ManagedLLMStream):
    """LLMStream implementation for OpenAI-compatible clients."""

    def __init__(
        self,
        stream: AsyncStream[ChatCompletionChunk],
        *,
        param: llm_param.LLMCallParameter,
        metadata_tracker: MetadataTracker,
        reasoning_handler: ChatReasoningParser | None = None,
        on_event: Callable[[object], None] | None = None,
        provider_prefix: str = "",
        read_timeout: float | None = None,
    ) -> None:
        self._stream = stream
        self._param = param
        self._metadata_tracker = metadata_tracker
        self._reasoning_handler = reasoning_handler or ChatReasoningParser(param_model=str(param.model_id))
        self._on_event = on_event
        self._provider_prefix = provider_prefix
        self._read_timeout = read_timeout
        self._state = StreamStateManager(
            param_model=str(param.model_id),
        )
        super().__init__(self._state)

    async def _iter_items(self) -> AsyncGenerator[message.LLMStreamItem]:
        async for item in parse_chat_completions_stream(
            self._stream,
            state=self._state,
            param=self._param,
            metadata_tracker=self._metadata_tracker,
            reasoning_handler=self._reasoning_handler,
            on_event=self._on_event,
            provider_prefix=self._provider_prefix,
            read_timeout=self._read_timeout,
        ):
            yield item


async def request_chat_completions(
    client: openai.AsyncOpenAI,
    *,
    param: llm_param.LLMCallParameter,
    payload: CompletionCreateParamsStreaming,
    extra_body: dict[str, object],
    extra_headers: dict[str, str],
    metadata_tracker: MetadataTracker,
    reasoning_handler: ChatReasoningParser | None = None,
    timeout: float | httpx.Timeout | openai.NotGiven = openai.NOT_GIVEN,
    provider_prefix: str = "",
) -> LLMStreamABC:
    log_debug(
        lambda: debug_json({**payload, **extra_body}),
        debug_type=DebugType.LLM_PAYLOAD,
    )

    try:
        stream = await client.chat.completions.create(
            **payload,
            extra_body=extra_body,
            extra_headers=extra_headers,
            timeout=timeout,
        )
    except (openai.OpenAIError, httpx.HTTPError) as e:
        return error_llm_stream(metadata_tracker, error=provider_exception_item(e))

    def on_event(event: object) -> None:
        log_debug(
            cast(ChatCompletionChunk, event).model_dump_json(exclude_none=True),
            debug_type=DebugType.LLM_STREAM,
        )

    effective_timeout = client.timeout if isinstance(timeout, openai.NotGiven) else timeout
    read_timeout = effective_timeout.read if isinstance(effective_timeout, httpx.Timeout) else effective_timeout
    return OpenAILLMStream(
        stream,
        param=param,
        metadata_tracker=metadata_tracker,
        reasoning_handler=reasoning_handler,
        on_event=on_event,
        provider_prefix=provider_prefix,
        read_timeout=read_timeout if isinstance(read_timeout, (float, int)) else None,
    )
