import asyncio
import json
import os
from collections.abc import AsyncGenerator, AsyncIterable
from typing import Any, Literal, cast, override

import httpx
import openai
from openai import AsyncOpenAI
from openai.types import responses
from openai.types.responses.response_create_params import Reasoning, ResponseCreateParamsBase
from websockets.exceptions import WebSocketException

from klaude_code.const import CHATGPT_USAGE_LIMIT_CODES, CHATGPT_USAGE_SETTINGS_URL
from klaude_code.llm.client import LLMClientABC, LLMStreamABC, session_headers
from klaude_code.llm.http import create_async_http_client, create_http_timeout, is_mock_http_client
from klaude_code.llm.input_common import apply_config_defaults
from klaude_code.llm.openai_responses.input import convert_history_to_input, convert_tool_schema
from klaude_code.llm.openai_responses.websocket import (
    ResponsesWebSocketSession,
    WebSocketFallbackRequired,
    responses_websocket_enabled,
)
from klaude_code.llm.registry import register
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
from klaude_code.llm.usage import MetadataTracker
from klaude_code.log import DebugType, debug_json, log_debug
from klaude_code.protocol import llm_param, message, tools
from klaude_code.protocol.model_id import build_prompt_cache_payload, is_gpt5_plus_model
from klaude_code.protocol.models import AssistantPhase, StopReason, Usage
from klaude_code.protocol.system_prompt import strip_system_prompt_boundary

_OPENAI_USER_AGENT = "klaude-code/2"


_VALID_ASSISTANT_PHASES: frozenset[str] = frozenset({"commentary", "partial_answer", "final_answer"})


def _normalize_assistant_phase(raw: object) -> AssistantPhase | None:
    if isinstance(raw, str) and raw in _VALID_ASSISTANT_PHASES:
        return cast(AssistantPhase, raw)
    return None


def _merge_assistant_phase(
    current: AssistantPhase | None,
    candidate: AssistantPhase | None,
) -> AssistantPhase | None:
    if candidate is None:
        return current
    if candidate == "final_answer":
        return "final_answer"
    if candidate == "partial_answer" and current != "final_answer":
        return "partial_answer"
    return current or candidate


def _log_response_diagnostic_headers(stream: object) -> None:
    response = getattr(stream, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return
    diag: dict[str, str] = {}
    for key in ("openai-model", "x-openai-model", "x-reasoning-included", "x-request-id", "x-oai-request-id", "cf-ray"):
        val = headers.get(key)
        if val:
            diag[key] = str(val)
    if diag:
        log_debug("[response.headers]", json.dumps(diag, sort_keys=True), debug_type=DebugType.LLM_STREAM)


def _freeform_enabled(model_id: str | None, *, is_volces_base_url: bool = False) -> bool:
    if is_volces_base_url:
        return False
    if os.environ.get("KLAUDE_OPENAI_FREEFORM", "1") == "0":
        return False
    return is_gpt5_plus_model(model_id)


def build_payload(
    param: llm_param.LLMCallParameter,
    *,
    is_volces_base_url: bool = False,
) -> ResponseCreateParamsBase:
    """Build OpenAI Responses API request parameters with routing fields ordered first."""
    enable_freeform = _freeform_enabled(param.model_id, is_volces_base_url=is_volces_base_url)
    inputs = convert_history_to_input(
        param.input,
        param.model_id,
        function_call_output_string=is_volces_base_url,
        include_input_status=is_volces_base_url,
        enable_freeform=enable_freeform,
    )
    wire_tools = convert_tool_schema(param.tools, enable_freeform=enable_freeform)

    # Order small routing/control fields ahead of large input/tools payloads.
    payload: ResponseCreateParamsBase = {
        "model": str(param.model_id),
        "store": False,
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "max_output_tokens": param.max_tokens,
    }

    if param.service_tier:
        cast(dict[str, Any], payload)["service_tier"] = param.service_tier
    elif param.fast_mode:
        payload["service_tier"] = "priority"  # type: ignore[typeddict-item]

    if not is_volces_base_url:
        payload["prompt_cache_key"] = param.prompt_cache_key or param.session_id or ""
        payload.update(
            cast(ResponseCreateParamsBase, build_prompt_cache_payload(param.model_id, param.cache_retention))
        )
        payload["include"] = ["reasoning.encrypted_content"]

    # Strict OpenAI-compatible upstreams reject explicit null for temperature;
    # only send it when set.
    if param.temperature is not None:
        payload["temperature"] = param.temperature

    if param.thinking and (
        param.thinking.reasoning_effort or param.thinking.reasoning_mode or param.thinking.reasoning_context
    ):
        reasoning: dict[str, Any] = {}
        if param.thinking.reasoning_effort:
            reasoning["effort"] = param.thinking.reasoning_effort
        if param.thinking.reasoning_mode:
            reasoning["mode"] = param.thinking.reasoning_mode
        if param.thinking.reasoning_context:
            reasoning["context"] = param.thinking.reasoning_context
        if param.thinking.reasoning_summary:
            reasoning["summary"] = param.thinking.reasoning_summary
        payload["reasoning"] = cast(Reasoning, reasoning)

    if param.verbosity:
        # Our verbosity literal ("max") is wider than the SDK's TypedDict declaration.
        payload["text"] = {"verbosity": cast(Literal["low", "medium", "high"], param.verbosity)}

    payload["instructions"] = strip_system_prompt_boundary(param.system)
    payload["tools"] = wire_tools
    payload["input"] = inputs

    return payload


class ResponsesStreamStateManager:
    """Manages streaming state for Responses API and provides partial message access.

    Accumulates parts directly during streaming to support get_partial_message()
    for cancellation scenarios. Merges consecutive text parts of the same type.
    Each reasoning summary is kept as a separate ThinkingTextPart.
    """

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        self.response_id: str | None = None
        self.assistant_parts: list[message.Part] = []
        self.assistant_phase: AssistantPhase | None = None
        self.end_turn: bool | None = None
        self.stop_reason: StopReason | None = None
        self._new_thinking_part: bool = True  # Start fresh for first thinking part
        self._summary_count: int = 0  # Track number of summary parts seen
        self._output_part_indices: dict[int, list[int]] = {}
        self._last_text_output_index: int | None = None

    def set_assistant_phase(self, phase: object) -> AssistantPhase | None:
        normalized = _normalize_assistant_phase(phase)
        self.assistant_phase = _merge_assistant_phase(self.assistant_phase, normalized)
        return normalized

    def tag_output_phase(self, output_index: int, phase: AssistantPhase | None) -> None:
        if phase is None:
            return
        for idx in self._output_part_indices.get(output_index, ()):
            if 0 <= idx < len(self.assistant_parts):
                part = self.assistant_parts[idx]
                if isinstance(part, message.TextPart) and part.phase is None:
                    self.assistant_parts[idx] = message.TextPart(text=part.text, phase=phase)

    def discard_output_index(self, output_index: int) -> None:
        """Remove any accumulated text parts associated with an interrupted output_index."""
        indices = self._output_part_indices.pop(output_index, None)
        if not indices:
            return
        remove_set = set(indices)
        kept: list[message.Part] = []
        index_remap: dict[int, int] = {}
        for old_idx, part in enumerate(self.assistant_parts):
            if old_idx in remove_set:
                continue
            index_remap[old_idx] = len(kept)
            kept.append(part)
        self.assistant_parts = kept
        remapped: dict[int, list[int]] = {}
        for out_idx, part_idxs in self._output_part_indices.items():
            new_idxs = [index_remap[i] for i in part_idxs if i in index_remap]
            if new_idxs:
                remapped[out_idx] = new_idxs
        self._output_part_indices = remapped

    def start_new_thinking_part(self) -> bool:
        """Mark that the next thinking text should create a new ThinkingTextPart.

        Returns True if this is not the first summary part (needs separator).
        """
        self._new_thinking_part = True
        needs_separator = self._summary_count > 0
        self._summary_count += 1
        return needs_separator

    def append_thinking_text(self, text: str) -> None:
        """Append thinking text, merging with previous ThinkingTextPart if in same summary."""
        if (
            append_thinking_text_part(
                self.assistant_parts,
                text,
                model_id=self.model_id,
                force_new=self._new_thinking_part,
            )
            is not None
        ):
            self._new_thinking_part = False

    def append_text(
        self,
        text: str,
        *,
        phase: AssistantPhase | None = None,
        output_index: int | None = None,
    ) -> None:
        """Append text, keeping distinct output_index items in separate TextParts."""
        if (
            output_index is not None
            and self._last_text_output_index is not None
            and output_index != self._last_text_output_index
        ):
            self.assistant_parts.append(message.TextPart(text=text, phase=phase))
            idx: int | None = len(self.assistant_parts) - 1
        else:
            idx = append_text_part(self.assistant_parts, text, phase=phase)
        if idx is not None and output_index is not None:
            self._last_text_output_index = output_index
            indices = self._output_part_indices.setdefault(output_index, [])
            if not indices or indices[-1] != idx:
                indices.append(idx)

    def append_thinking_signature(self, signature: str) -> None:
        """Append a ThinkingSignaturePart after the current part."""
        self.assistant_parts.append(
            message.ThinkingSignaturePart(
                signature=signature,
                model_id=self.model_id,
                format="openai-responses",
            )
        )

    def append_tool_call(
        self,
        call_id: str,
        item_id: str | None,
        name: str,
        arguments_json: str,
        *,
        custom_input: str | None = None,
    ) -> None:
        """Append a ToolCallPart."""
        self.assistant_parts.append(
            message.ToolCallPart(
                call_id=call_id,
                id=item_id,
                tool_name=name,
                arguments_json=arguments_json,
                custom_input=custom_input,
            )
        )

    def get_partial_parts(self) -> list[message.Part]:
        """Get accumulated parts for error/interrupt recovery, excluding tool calls and thinking."""
        return build_partial_parts(self.assistant_parts)

    def get_partial_message(self) -> message.AssistantMessage | None:
        """Build a partial AssistantMessage from accumulated state.

        Returns None if no content has been accumulated yet.
        """
        return build_partial_message(
            self.assistant_parts,
            response_id=self.response_id,
            phase=self.assistant_phase,
        )


async def parse_responses_stream(
    stream: AsyncIterable[responses.ResponseStreamEvent],
    *,
    state: ResponsesStreamStateManager,
    param: llm_param.LLMCallParameter,
    metadata_tracker: MetadataTracker,
) -> AsyncGenerator[message.LLMStreamItem]:
    """Parse OpenAI Responses API stream events into stream items."""

    def map_stop_reason(status: str | None, reason: str | None) -> StopReason | None:
        if reason:
            normalized = reason.strip().lower()
            if normalized in {"max_output_tokens", "length", "max_tokens"}:
                return "length"
            if normalized in {"content_filter", "safety"}:
                return "error"
            if normalized in {"cancelled", "canceled", "aborted", "interrupted"}:
                return "aborted"
        if status == "completed":
            return "stop"
        if status in {"failed", "error"}:
            return "error"
        return None

    def record_response_done(response: responses.Response) -> str | None:
        error_reason: str | None = None
        if response.incomplete_details is not None:
            error_reason = response.incomplete_details.reason
        if response.usage is not None:
            input_details = response.usage.input_tokens_details
            metadata_tracker.set_usage(
                Usage(
                    input_tokens=response.usage.input_tokens,
                    output_tokens=response.usage.output_tokens,
                    cached_tokens=input_details.cached_tokens,
                    cache_write_tokens=getattr(input_details, "cache_write_tokens", 0) or 0,
                    reasoning_tokens=response.usage.output_tokens_details.reasoning_tokens,
                    context_size=response.usage.total_tokens,
                    context_limit=param.context_limit,
                    max_tokens=param.max_tokens,
                )
            )
        raw_end_turn = getattr(response, "end_turn", None)
        if isinstance(raw_end_turn, bool):
            state.end_turn = raw_end_turn
        metadata_tracker.set_model_name(str(param.model_id))
        metadata_tracker.set_response_id(state.response_id)
        state.stop_reason = map_stop_reason(response.status, error_reason)
        return error_reason

    completed_tool_ids: set[str] = set()

    def append_tool_call(item: responses.ResponseFunctionToolCall | responses.ResponseCustomToolCall) -> None:
        if item.call_id in completed_tool_ids:
            return
        completed_tool_ids.add(item.call_id)
        if isinstance(item, responses.ResponseCustomToolCall):
            raw_input = item.input
            key = "patch" if item.name == tools.APPLY_PATCH else "input"
            state.append_tool_call(
                call_id=item.call_id,
                item_id=item.id,
                name=item.name,
                arguments_json=json.dumps({key: raw_input}, ensure_ascii=False),
                custom_input=raw_input,
            )
            return
        state.append_tool_call(
            call_id=item.call_id,
            item_id=item.id,
            name=item.name,
            arguments_json=item.arguments.strip(),
        )

    _log_response_diagnostic_headers(stream)
    progress = StreamProgress[responses.ResponseStreamEvent]()
    seen_text_blocks: set[tuple[int, int]] = set()
    output_phases: dict[int, AssistantPhase] = {}

    def record_output_text(item: responses.ResponseOutputMessage, output_index: int) -> str:
        item_phase = state.set_assistant_phase(getattr(item, "phase", None))
        if item_phase is not None:
            output_phases[output_index] = item_phase
            state.tag_output_phase(output_index, item_phase)
        effective_phase = item_phase or output_phases.get(output_index)
        missing_text: list[str] = []
        for content_index, part in enumerate(item.content):
            key = (output_index, content_index)
            if key not in seen_text_blocks and isinstance(part, responses.ResponseOutputText) and part.text:
                missing_text.append(part.text)
                seen_text_blocks.add(key)
        text = "\n".join(missing_text)
        if text:
            progress.mark()
            metadata_tracker.record_token()
            state.append_text(text, phase=effective_phase, output_index=output_index)
        return text

    pending_tool_calls: dict[str, responses.ResponseFunctionToolCall | responses.ResponseCustomToolCall] = {}
    interrupted_output_indices: set[int] = set()
    terminal_received = False
    try:
        async with progress.events(stream) as stream_events:
            async for event in stream_events:
                log_debug(
                    f"[{event.type}]",
                    event.model_dump_json(exclude_none=True),
                    debug_type=DebugType.LLM_STREAM,
                )
                match event:
                    case responses.ResponseCreatedEvent() as event:
                        state.response_id = event.response.id
                    case responses.ResponseErrorEvent() as event:
                        nested_raw = getattr(event, "error", None)
                        nested: dict[str, object] | None = (
                            cast(dict[str, object], nested_raw) if isinstance(nested_raw, dict) else None
                        )
                        nested_message = nested.get("message") if nested else None
                        nested_code = nested.get("code") if nested else None
                        if not isinstance(nested_message, str):
                            nested_message = None
                        if not isinstance(nested_code, str):
                            nested_code = None
                        error_message = event.message or nested_message or "LLM response failed"
                        code = event.code or nested_code
                        if code:
                            error_message = f"{error_message} ({code})"
                            if code in CHATGPT_USAGE_LIMIT_CODES:
                                error_message = (
                                    f"{error_message}\nChatGPT plan usage limit reached."
                                    f" Manage usage at {CHATGPT_USAGE_SETTINGS_URL}"
                                )
                        status = getattr(event, "status", None)
                        yield message.StreamErrorItem.from_provider_error(
                            error_message, status_code=status if isinstance(status, int) else None, code=code
                        )
                        state.stop_reason = "error"
                        break
                    case responses.ResponseReasoningSummaryPartAddedEvent():
                        # New reasoning summary part started, ensure it becomes a new ThinkingTextPart
                        needs_separator = state.start_new_thinking_part()
                        if needs_separator:
                            # Add blank lines between summary parts for visual separation
                            yield message.ThinkingTextDelta(content="  \n  \n", response_id=state.response_id)
                    case (
                        responses.ResponseReasoningSummaryTextDeltaEvent() | responses.ResponseReasoningTextDeltaEvent()
                    ):
                        if event.delta:
                            progress.mark()
                            metadata_tracker.record_token()
                            state.append_thinking_text(event.delta)
                            yield message.ThinkingTextDelta(content=event.delta, response_id=state.response_id)
                    case responses.ResponseReasoningSummaryTextDoneEvent() as event:
                        # Fallback: if no delta was received but done has full text, use it
                        if event.text:
                            # Check if we already have content for this summary by seeing if last part matches
                            last_part = state.assistant_parts[-1] if state.assistant_parts else None
                            if not isinstance(last_part, message.ThinkingTextPart) or not last_part.text:
                                progress.mark()
                                state.append_thinking_text(event.text)
                    case responses.ResponseTextDeltaEvent() as event:
                        if event.delta:
                            out_idx = getattr(event, "output_index", 0)
                            seen_text_blocks.add((out_idx, getattr(event, "content_index", 0)))
                            progress.mark()
                            metadata_tracker.record_token()
                            state.append_text(
                                event.delta,
                                phase=output_phases.get(out_idx),
                                output_index=out_idx,
                            )
                            yield message.AssistantTextDelta(content=event.delta, response_id=state.response_id)
                    case responses.ResponseOutputItemAddedEvent() as event:
                        if isinstance(event.item, responses.ResponseOutputMessage):
                            added_phase = state.set_assistant_phase(getattr(event.item, "phase", None))
                            if added_phase is not None:
                                output_phases[event.output_index] = added_phase
                                state.tag_output_phase(event.output_index, added_phase)
                        if isinstance(
                            event.item, (responses.ResponseFunctionToolCall, responses.ResponseCustomToolCall)
                        ):
                            pending_tool_calls[event.item.call_id] = event.item
                            progress.mark()
                            metadata_tracker.record_token()
                            yield message.ToolCallStartDelta(
                                response_id=state.response_id,
                                call_id=event.item.call_id,
                                name=event.item.name,
                            )
                    case (
                        (
                            responses.ResponseFunctionCallArgumentsDeltaEvent()
                            | responses.ResponseCustomToolCallInputDeltaEvent()
                        ) as event
                    ) if event.delta:
                        progress.mark()
                    case responses.ResponseOutputItemDoneEvent() as event:
                        match event.item:
                            case responses.ResponseReasoningItem() as item:
                                if item.encrypted_content:
                                    progress.mark()
                                    state.append_thinking_signature(item.encrypted_content)
                            case responses.ResponseOutputMessage() as item:
                                if text := record_output_text(item, event.output_index):
                                    yield message.AssistantTextDelta(content=text, response_id=state.response_id)
                            case (responses.ResponseFunctionToolCall() | responses.ResponseCustomToolCall()) as item:
                                pending_tool_calls.pop(item.call_id, None)
                                progress.mark()
                                metadata_tracker.record_token()
                                append_tool_call(item)
                            case _:
                                pass
                    case responses.ResponseCompletedEvent() | responses.ResponseIncompleteEvent():
                        terminal_received = True
                        state.response_id = state.response_id or event.response.id
                        error_reason = record_response_done(event.response)
                        if state.stop_reason == "aborted":
                            # On mid-stream interrupt (discard_partial_items), replace uncommitted partial
                            # parts with only the completed items the server actually committed in response.output.
                            retained = list(event.response.output) if isinstance(event.response.output, list) else []
                            state.assistant_parts.clear()
                            state._output_part_indices.clear()
                            state._last_text_output_index = None
                            seen_text_blocks.clear()
                            completed_tool_ids.clear()
                            pending_tool_calls.clear()
                            for index, output_item in enumerate(retained):
                                if index in interrupted_output_indices:
                                    continue
                                if getattr(output_item, "status", None) in {"incomplete", "in_progress"}:
                                    continue
                                if isinstance(output_item, responses.ResponseOutputMessage):
                                    record_output_text(output_item, index)
                                elif isinstance(
                                    output_item, (responses.ResponseFunctionToolCall, responses.ResponseCustomToolCall)
                                ):
                                    append_tool_call(output_item)
                                elif (
                                    isinstance(output_item, responses.ResponseReasoningItem)
                                    and output_item.encrypted_content
                                ):
                                    state.append_thinking_signature(output_item.encrypted_content)
                            break

                        for index, output_item in enumerate(event.response.output):
                            if isinstance(output_item, responses.ResponseOutputMessage):
                                if text := record_output_text(output_item, index):
                                    yield message.AssistantTextDelta(content=text, response_id=state.response_id)
                            elif isinstance(
                                output_item, (responses.ResponseFunctionToolCall, responses.ResponseCustomToolCall)
                            ):
                                if state.stop_reason == "stop":
                                    append_tool_call(output_item)
                                elif state.stop_reason == "length":
                                    pending_tool_calls[output_item.call_id] = output_item

                        if state.stop_reason == "length":
                            for item in pending_tool_calls.values():
                                append_tool_call(item)
                        elif event.response.status != "completed" and state.stop_reason != "aborted":
                            error_message = f"LLM response finished with status '{event.response.status}'"
                            if error_reason:
                                error_message = f"{error_message}: {error_reason}"
                            yield message.StreamErrorItem(error=error_message)
                            state.stop_reason = "error"
                        break
                    case responses.ResponseFailedEvent() as event:
                        record_response_done(event.response)
                        error = event.response.error
                        error_message = error.message if error else "LLM response failed"
                        if error and error.code:
                            error_message = f"{error_message} ({error.code})"
                            if error.code in CHATGPT_USAGE_LIMIT_CODES:
                                error_message = (
                                    f"{error_message}\nChatGPT plan usage limit reached."
                                    f" Manage usage at {CHATGPT_USAGE_SETTINGS_URL}"
                                )
                        yield message.StreamErrorItem.from_provider_error(
                            error_message, code=error.code if error else None
                        )
                        state.stop_reason = "error"
                        break
                    case _:
                        if getattr(event, "type", None) == "response.output_item.interrupted":
                            out_idx = getattr(event, "output_index", None)
                            if isinstance(out_idx, int):
                                interrupted_output_indices.add(out_idx)
                                state.discard_output_index(out_idx)
                        else:
                            log_debug(
                                "[Unhandled stream event]",
                                str(event),
                                debug_type=DebugType.LLM_STREAM,
                            )
    except (openai.OpenAIError, httpx.HTTPError, WebSocketException, OSError, json.JSONDecodeError, ImportError) as e:
        yield provider_exception_item(e, state.assistant_parts)
        state.stop_reason = "error"

    if not terminal_received and state.stop_reason != "error":
        yield message.StreamErrorItem(
            error="Responses stream ended before response.completed or response.incomplete",
            error_kind="premature_eof",
            retryable=True,
            had_reasoning=any(isinstance(part, message.ThinkingTextPart) for part in state.assistant_parts),
        )
        state.stop_reason = "error"

    metadata_tracker.set_response_id(state.response_id)
    metadata = metadata_tracker.finalize()
    # On error, use partial parts (excluding incomplete tool calls) for potential prefill on retry
    parts = state.get_partial_parts() if state.stop_reason == "error" else list(state.assistant_parts)
    yield message.AssistantMessage(
        parts=parts,
        response_id=state.response_id,
        phase=state.assistant_phase,
        end_turn=state.end_turn,
        usage=metadata,
        stop_reason=state.stop_reason,
    )


class ResponsesLLMStream(ManagedLLMStream):
    """LLMStream implementation for Responses API clients."""

    def __init__(
        self,
        stream: AsyncIterable[responses.ResponseStreamEvent],
        *,
        param: llm_param.LLMCallParameter,
        metadata_tracker: MetadataTracker,
    ) -> None:
        self._stream = stream
        self._param = param
        self._metadata_tracker = metadata_tracker
        self._state = ResponsesStreamStateManager(str(param.model_id))
        super().__init__(self._state)

    @property
    @override
    def supports_mid_stream_interrupt(self) -> bool:
        return bool(getattr(self._stream, "supports_mid_stream_interrupt", False))

    @override
    async def request_interrupt(self) -> bool:
        handler = getattr(self._stream, "request_interrupt", None)
        if handler is None:
            return False
        return bool(await handler())

    @override
    async def aclose(self) -> None:
        closer = getattr(self._stream, "close", None) or getattr(self._stream, "aclose", None)
        if closer is not None:
            await closer()

    def _iter_items(self) -> AsyncGenerator[message.LLMStreamItem]:
        return parse_responses_stream(
            self._stream,
            state=self._state,
            param=self._param,
            metadata_tracker=self._metadata_tracker,
        )


@register(llm_param.LLMClientProtocol.RESPONSES)
class ResponsesClient(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter):
        super().__init__(config)
        self.client = self._create_client(config)
        sdk_base_url = getattr(self.client, "base_url", None)
        effective_base_url = str(sdk_base_url).rstrip("/") if sdk_base_url else config.base_url
        self._is_volces_base_url = bool(effective_base_url and "volces.com" in effective_base_url.lower())
        self._ws_session: ResponsesWebSocketSession | None = (
            ResponsesWebSocketSession(
                base_url=effective_base_url,
                get_headers=self._ws_headers,
            )
            if not self._is_volces_base_url
            and responses_websocket_enabled(effective_base_url)
            and not is_mock_http_client(self.client)
            else None
        )

    def _ws_headers(self, extra_headers: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"User-Agent": _OPENAI_USER_AGENT}
        api_key = self._config.api_key or getattr(self.client, "api_key", None)
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        organization = getattr(self.client, "organization", None)
        if organization:
            headers["OpenAI-Organization"] = organization
        project = getattr(self.client, "project", None)
        if project:
            headers["OpenAI-Project"] = project
        if extra_headers:
            headers.update(extra_headers)
        return headers

    @override
    async def aclose(self) -> None:
        if self._ws_session is not None:
            await self._ws_session.aclose()
        close_http = getattr(self.client, "close", None)
        if close_http is not None:
            await close_http()

    def _create_client(self, config: llm_param.LLMConfigParameter) -> AsyncOpenAI:
        """Create the provider SDK client."""
        return AsyncOpenAI(
            api_key=config.api_key,
            base_url=config.base_url,
            default_headers={"User-Agent": _OPENAI_USER_AGENT},
            max_retries=0,
            timeout=create_http_timeout(),
            http_client=create_async_http_client(),
        )

    def _build_payload(self, param: llm_param.LLMCallParameter) -> ResponseCreateParamsBase:
        return build_payload(param, is_volces_base_url=self._is_volces_base_url)

    @override
    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        param = apply_config_defaults(param, self.get_llm_config())

        metadata_tracker = MetadataTracker(cost_config=self.get_llm_config().cost)

        # Payload building re-encodes history images; keep it off the event loop.
        payload = await asyncio.to_thread(self._build_payload, param)

        log_debug(
            lambda: debug_json(payload),
            debug_type=DebugType.LLM_PAYLOAD,
        )
        extra_headers = session_headers(self.get_llm_config().provider_name, param.session_id)
        if param.before_dispatch is not None:
            param.before_dispatch()

        if self._ws_session is not None and not self._ws_session.is_disabled:
            try:
                ws_stream = await self._ws_session.start_turn(
                    cast(dict[str, Any], payload),
                    extra_headers=extra_headers,
                )
                return ResponsesLLMStream(ws_stream, param=param, metadata_tracker=metadata_tracker)
            except WebSocketFallbackRequired as exc:
                log_debug(f"Responses WebSocket fallback to HTTP SSE: {exc}", debug_type=DebugType.LLM_STREAM)

        # These structures already use wire field names. Bypass SDK schema traversal.
        extra_body = {"input": payload.pop("input"), "tools": payload.pop("tools")}
        try:
            stream = await self.client.responses.create(
                **payload,
                stream=True,
                extra_body=extra_body,
                extra_headers=extra_headers,
            )
        except (openai.OpenAIError, httpx.HTTPError) as e:
            return error_llm_stream(metadata_tracker, error=provider_exception_item(e))

        return ResponsesLLMStream(stream, param=param, metadata_tracker=metadata_tracker)
