import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterable
from typing import Any, Literal, cast, override

import httpx
import openai
from openai import AsyncAzureOpenAI, AsyncOpenAI
from openai.types import responses
from openai.types.responses.response_create_params import Reasoning, ResponseCreateParamsBase

from klaude_code.const import CHATGPT_USAGE_LIMIT_CODES, CHATGPT_USAGE_SETTINGS_URL
from klaude_code.llm.client import LLMClientABC, LLMStreamABC, session_headers
from klaude_code.llm.http import create_async_http_client, create_http_timeout
from klaude_code.llm.input_common import apply_config_defaults
from klaude_code.llm.openai_compatible.stream import StreamProgress, provider_error_stream, provider_exception_item
from klaude_code.llm.openai_responses.input import convert_history_to_input, convert_tool_schema
from klaude_code.llm.openai_responses.prompt_cache import build_prompt_cache_payload
from klaude_code.llm.registry import register
from klaude_code.llm.stream_parts import (
    append_text_part,
    append_thinking_text_part,
    build_partial_message,
    build_partial_parts,
)
from klaude_code.llm.usage import MetadataTracker
from klaude_code.log import DebugType, debug_json, log_debug
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.models import AssistantPhase, StopReason, Usage
from klaude_code.protocol.system_prompt import strip_system_prompt_boundary

_OPENAI_USER_AGENT = "klaude-code/2"


def _merge_assistant_phase(
    current: AssistantPhase | None,
    candidate: AssistantPhase | None,
) -> AssistantPhase | None:
    if candidate is None:
        return current
    if candidate == "final_answer":
        return "final_answer"
    return current or candidate


def build_payload(
    param: llm_param.LLMCallParameter,
    *,
    is_volces_base_url: bool = False,
) -> ResponseCreateParamsBase:
    """Build OpenAI Responses API request parameters."""
    inputs = convert_history_to_input(
        param.input,
        param.model_id,
        function_call_output_string=is_volces_base_url,
        include_input_status=is_volces_base_url,
    )
    tools = convert_tool_schema(param.tools)

    payload: ResponseCreateParamsBase = {
        "model": str(param.model_id),
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "store": False,
        "max_output_tokens": param.max_tokens,
        "input": inputs,
        "instructions": strip_system_prompt_boundary(param.system),
        "tools": tools,
    }

    # Strict OpenAI-compatible upstreams reject explicit null for temperature;
    # only send it when set.
    if param.temperature is not None:
        payload["temperature"] = param.temperature

    if not is_volces_base_url:
        payload["prompt_cache_key"] = param.prompt_cache_key or param.session_id or ""

    if not is_volces_base_url:
        payload.update(build_prompt_cache_payload(param.model_id, param.cache_retention))

    if not is_volces_base_url:
        payload["include"] = ["reasoning.encrypted_content"]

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

    if param.fast_mode:
        payload["service_tier"] = "priority"  # type: ignore[typeddict-item]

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
        self.stop_reason: StopReason | None = None
        self._new_thinking_part: bool = True  # Start fresh for first thinking part
        self._summary_count: int = 0  # Track number of summary parts seen

    def set_assistant_phase(self, phase: AssistantPhase | None) -> None:
        self.assistant_phase = _merge_assistant_phase(self.assistant_phase, phase)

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

    def append_text(self, text: str) -> None:
        """Append text, merging with previous TextPart if possible."""
        append_text_part(self.assistant_parts, text)

    def append_thinking_signature(self, signature: str) -> None:
        """Append a ThinkingSignaturePart after the current part."""
        self.assistant_parts.append(
            message.ThinkingSignaturePart(
                signature=signature,
                model_id=self.model_id,
                format="openai-responses",
            )
        )

    def append_tool_call(self, call_id: str, item_id: str | None, name: str, arguments_json: str) -> None:
        """Append a ToolCallPart."""
        self.assistant_parts.append(
            message.ToolCallPart(
                call_id=call_id,
                id=item_id,
                tool_name=name,
                arguments_json=arguments_json,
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
            if normalized in {"cancelled", "canceled", "aborted"}:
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
        metadata_tracker.set_model_name(str(param.model_id))
        metadata_tracker.set_response_id(state.response_id)
        state.stop_reason = map_stop_reason(response.status, error_reason)
        return error_reason

    completed_tool_ids: set[str] = set()

    def append_tool_call(item: responses.ResponseFunctionToolCall) -> None:
        if item.call_id in completed_tool_ids:
            return
        completed_tool_ids.add(item.call_id)
        state.append_tool_call(
            call_id=item.call_id,
            item_id=item.id,
            name=item.name,
            arguments_json=item.arguments.strip(),
        )

    progress = StreamProgress[responses.ResponseStreamEvent]()
    seen_text_blocks: set[tuple[int, int]] = set()

    def record_output_text(item: responses.ResponseOutputMessage, output_index: int) -> str:
        state.set_assistant_phase(item.phase)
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
            state.append_text(text)
        return text

    pending_tool_calls: dict[str, responses.ResponseFunctionToolCall] = {}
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
                            seen_text_blocks.add(
                                (getattr(event, "output_index", 0), getattr(event, "content_index", 0))
                            )
                            progress.mark()
                            metadata_tracker.record_token()
                            state.append_text(event.delta)
                            yield message.AssistantTextDelta(content=event.delta, response_id=state.response_id)
                    case responses.ResponseOutputItemAddedEvent() as event:
                        if isinstance(event.item, responses.ResponseOutputMessage):
                            state.set_assistant_phase(event.item.phase)
                        if isinstance(event.item, responses.ResponseFunctionToolCall):
                            pending_tool_calls[event.item.call_id] = event.item
                            progress.mark()
                            metadata_tracker.record_token()
                            yield message.ToolCallStartDelta(
                                response_id=state.response_id,
                                call_id=event.item.call_id,
                                name=event.item.name,
                            )
                    case responses.ResponseFunctionCallArgumentsDeltaEvent() as event if event.delta:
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
                            case responses.ResponseFunctionToolCall() as item:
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
                        for index, output_item in enumerate(event.response.output):
                            if isinstance(output_item, responses.ResponseOutputMessage):
                                if text := record_output_text(output_item, index):
                                    yield message.AssistantTextDelta(content=text, response_id=state.response_id)
                            elif isinstance(output_item, responses.ResponseFunctionToolCall):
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
                        log_debug(
                            "[Unhandled stream event]",
                            str(event),
                            debug_type=DebugType.LLM_STREAM,
                        )
    except (openai.OpenAIError, httpx.HTTPError, OSError, json.JSONDecodeError, ImportError) as e:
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
        usage=metadata,
        stop_reason=state.stop_reason,
    )


class ResponsesLLMStream(LLMStreamABC):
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
        self._completed = False

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        async for item in parse_responses_stream(
            self._stream,
            state=self._state,
            param=self._param,
            metadata_tracker=self._metadata_tracker,
        ):
            if isinstance(item, message.AssistantMessage):
                self._completed = True
            yield item

    def get_partial_message(self) -> message.AssistantMessage | None:
        if self._completed:
            return None
        return self._state.get_partial_message()


@register(llm_param.LLMClientProtocol.RESPONSES)
class ResponsesClient(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter):
        super().__init__(config)
        self._is_volces_base_url = bool(config.base_url and "volces.com" in config.base_url.lower())
        self.client = self._create_client(config)

    def _create_client(self, config: llm_param.LLMConfigParameter) -> AsyncAzureOpenAI | AsyncOpenAI:
        """Create the provider SDK client."""
        if config.is_azure:
            if not config.base_url:
                raise ValueError("Azure endpoint is required")
            return AsyncAzureOpenAI(
                api_key=config.api_key,
                azure_endpoint=str(config.base_url),
                api_version=config.azure_api_version,
                default_headers={"User-Agent": _OPENAI_USER_AGENT},
                max_retries=0,
                timeout=create_http_timeout(),
                http_client=create_async_http_client(),
            )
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

    @classmethod
    @override
    def create(cls, config: llm_param.LLMConfigParameter) -> "LLMClientABC":
        return cls(config)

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
            return provider_error_stream(metadata_tracker, provider_exception_item(e))

        return ResponsesLLMStream(stream, param=param, metadata_tracker=metadata_tracker)
