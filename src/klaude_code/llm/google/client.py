# pyright: reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false
# pyright: reportUnknownArgumentType=false
# pyright: reportAttributeAccessIssue=false
import asyncio
import warnings
from base64 import b64encode
from collections.abc import AsyncGenerator, AsyncIterator
from typing import Any, cast, override
from uuid import uuid4

import httpx
from google.genai import Client
from google.genai.errors import APIError
from google.genai.types import (
    ContentListUnion,
    FunctionCallingConfig,
    FunctionCallingConfigMode,
    GenerateContentConfig,
    GenerateContentResponse,
    GenerateContentResponseUsageMetadata,
    HttpOptions,
    PartialArg,
    ThinkingConfig,
    ThinkingLevel,
    ToolConfig,
)

from klaude_code.const import GEMINI4_HTTP_READ_TIMEOUT_S, LLM_HTTP_TIMEOUT_TOTAL
from klaude_code.llm.client import LLMClientABC, LLMStreamABC
from klaude_code.llm.google.input import convert_history_to_contents, convert_tool_schema
from klaude_code.llm.http import create_async_http_client
from klaude_code.llm.input_common import apply_config_defaults
from klaude_code.llm.json_stable import dumps_canonical_json
from klaude_code.llm.openai_compatible.stream import StreamProgress, provider_error_stream, provider_exception_item
from klaude_code.llm.registry import register
from klaude_code.llm.stop_reason import map_stop_reason
from klaude_code.llm.stream_parts import (
    append_text_part,
    append_thinking_text_part,
    build_partial_message,
    build_partial_parts,
)
from klaude_code.llm.usage import MetadataTracker
from klaude_code.log import DebugType, debug_json, log_debug
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import is_gemini4_model, supports_gemini_xhigh, supports_google_thinking
from klaude_code.protocol.models import StopReason, Usage
from klaude_code.protocol.system_prompt import strip_system_prompt_boundary

# Unified format for Google thought signatures
GOOGLE_THOUGHT_SIGNATURE_FORMAT = "google"

# Lowercase key: the SDK prepends its own telemetry label to an existing
# "user-agent" header instead of emitting a duplicate header.
_GOOGLE_USER_AGENT = "klaude-code/2"


def build_google_http_options(base_url: str | None, *, api_version: str) -> HttpOptions:
    # Passing a custom async client also pins genai to its httpx backend (it
    # would otherwise prefer aiohttp when that package is installed).
    kwargs: dict[str, Any] = {
        "timeout": int(LLM_HTTP_TIMEOUT_TOTAL * 1000),
        "headers": {"user-agent": _GOOGLE_USER_AGENT},
        "httpx_async_client": create_async_http_client(),
    }
    if base_url:
        # If base_url already contains version path, don't append api_version.
        kwargs["base_url"] = str(base_url)
    return HttpOptions(api_version="" if base_url else api_version, **kwargs)


def support_thinking(model_id: str | None) -> bool:
    return supports_google_thinking(model_id)


def convert_gemini_thinking_level(reasoning_effort: str | None) -> ThinkingLevel | None:
    """Convert reasoning_effort to Gemini ThinkingLevel."""
    if reasoning_effort is None:
        return None
    mapping: dict[str, ThinkingLevel] = {
        "xhigh": ThinkingLevel.HIGH,
        "high": ThinkingLevel.HIGH,
        "medium": ThinkingLevel.MEDIUM,
        "low": ThinkingLevel.LOW,
        "minimal": ThinkingLevel.MINIMAL,
        "none": ThinkingLevel.MINIMAL,
    }
    return mapping.get(reasoning_effort)


def _build_config(param: llm_param.LLMCallParameter) -> GenerateContentConfig:
    tool_list = convert_tool_schema(param.tools)
    tool_config: ToolConfig | None = None

    if tool_list:
        tool_config = ToolConfig(
            function_calling_config=FunctionCallingConfig(
                mode=FunctionCallingConfigMode.AUTO,
            )
        )

    thinking_config: ThinkingConfig | None = None
    if support_thinking(param.model_id):
        thinking_config: ThinkingConfig | None = ThinkingConfig(
            include_thoughts=True,
        )

        if is_gemini4_model(param.model_id):
            effort = (param.thinking.reasoning_effort if param.thinking else None) or "medium"
            if param.thinking and param.thinking.type == "disabled":
                effort = "low"
            effort = {"minimal": "low", "none": "low", "max": "high"}.get(effort, effort)
            thinking_config.thinking_level = (
                ThinkingLevel.XHIGH
                if effort == "xhigh" and supports_gemini_xhigh(param.model_id)
                else convert_gemini_thinking_level(effort)
            )
        elif param.thinking:
            if param.thinking.budget_tokens:
                thinking_config.thinking_budget = param.thinking.budget_tokens
            if param.thinking.reasoning_effort:
                thinking_config.thinking_level = convert_gemini_thinking_level(param.thinking.reasoning_effort)

    return GenerateContentConfig(
        system_instruction=strip_system_prompt_boundary(param.system),
        temperature=None if is_gemini4_model(param.model_id) else param.temperature,
        http_options=HttpOptions(timeout=int(GEMINI4_HTTP_READ_TIMEOUT_S * 1000))
        if is_gemini4_model(param.model_id)
        else None,
        max_output_tokens=param.max_tokens,
        tools=cast(Any, tool_list) if tool_list else None,
        tool_config=tool_config,
        thinking_config=thinking_config,
    )


def _usage_from_metadata(
    usage: GenerateContentResponseUsageMetadata | None,
    *,
    context_limit: int | None,
    max_tokens: int | None,
) -> Usage | None:
    if usage is None:
        return None

    # In Gemini usage metadata, prompt_token_count represents the full prompt tokens
    # (including cached tokens). cached_content_token_count is a subset of prompt tokens.
    cached = usage.cached_content_token_count or 0
    prompt = usage.prompt_token_count or 0
    response = usage.candidates_token_count or 0
    thoughts = usage.thoughts_token_count or 0

    total = usage.total_token_count
    if total is None:
        total = prompt + response + thoughts

    return Usage(
        input_tokens=prompt,
        cached_tokens=cached,
        output_tokens=response + thoughts,
        reasoning_tokens=thoughts,
        context_size=total,
        context_limit=context_limit,
        max_tokens=max_tokens,
    )


def _partial_arg_value(partial: PartialArg) -> str | float | bool | None:
    if partial.string_value is not None:
        return partial.string_value
    if partial.number_value is not None:
        return partial.number_value
    if partial.bool_value is not None:
        return partial.bool_value
    return None


def _merge_partial_args(dst: dict[str, Any], partial_args: list[PartialArg], continuing_paths: set[str]) -> None:
    for partial in partial_args:
        json_path = partial.json_path
        if not json_path or not json_path.startswith("$."):
            continue
        key = json_path[2:]
        if not key or any(ch in key for ch in "[]"):
            continue
        value = _partial_arg_value(partial)
        prefix = dst.get(key)
        if key in continuing_paths and isinstance(value, str) and isinstance(prefix, str):
            value = prefix + value
        dst[key] = value
        if partial.will_continue:
            continuing_paths.add(key)
        else:
            continuing_paths.discard(key)


def _encode_thought_signature(sig: bytes | str | None) -> str | None:
    """Encode thought signature bytes to base64 string."""
    if sig is None:
        return None
    if isinstance(sig, bytes):
        return b64encode(sig).decode("ascii")
    return sig


_GOOGLE_STOP_REASON_OVERRIDES: dict[str, StopReason] = {
    "stop": "stop",
    "length": "length",
    "safety": "error",
    "recitation": "error",
    "other": "error",
    "content_filter": "error",
    "blocked": "error",
    "blocklist": "error",
    "language": "error",
    "prohibited_content": "error",
    "spii": "error",
    "malformed_function_call": "error",
    "malformed_response": "error",
    "unexpected_tool_call": "error",
    "image_safety": "error",
    "image_prohibited_content": "error",
    "no_image": "error",
    "image_recitation": "error",
    "image_other": "error",
    "cancelled": "aborted",
    "canceled": "aborted",
    "aborted": "aborted",
}


def _map_finish_reason(reason: str) -> StopReason | None:
    normalized = reason.strip().lower()
    return map_stop_reason(normalized, _GOOGLE_STOP_REASON_OVERRIDES)


async def _iter_google_stream_chunks(
    stream: AsyncIterator[GenerateContentResponse],
) -> AsyncIterator[GenerateContentResponse]:
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message=r".* is not a valid FinishReason",
            category=UserWarning,
        )
        async for chunk in stream:
            yield chunk


class GoogleStreamStateManager:
    """Manages streaming state for Google LLM responses.

    Accumulates parts directly during streaming to support get_partial_message()
    for cancellation scenarios. Merges consecutive text parts of the same type.
    """

    def __init__(self, param_model: str) -> None:
        self.param_model = param_model
        self.assistant_parts: list[message.Part] = []
        self.response_id: str | None = None
        self.stop_reason: StopReason | None = None

    def append_thinking_text(self, text: str) -> None:
        """Append thinking text, merging with previous ThinkingTextPart if possible."""
        append_thinking_text_part(self.assistant_parts, text, model_id=self.param_model)

    def append_text(self, text: str) -> None:
        """Append text, merging with previous TextPart if possible."""
        append_text_part(self.assistant_parts, text)

    def append_thinking_signature(self, signature: str, *, standalone: bool | None = None) -> None:
        self.assistant_parts.append(
            message.ThinkingSignaturePart(
                signature=signature,
                model_id=self.param_model,
                format=GOOGLE_THOUGHT_SIGNATURE_FORMAT,
                standalone=standalone,
            )
        )

    def append_tool_call(self, call_id: str, name: str, arguments_json: str) -> None:
        """Append a ToolCallPart."""
        self.assistant_parts.append(
            message.ToolCallPart(
                call_id=call_id,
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
        return build_partial_message(self.assistant_parts, response_id=self.response_id)


async def parse_google_stream(
    stream: AsyncIterator[GenerateContentResponse],
    param: llm_param.LLMCallParameter,
    metadata_tracker: MetadataTracker,
    state: GoogleStreamStateManager,
    *,
    read_timeout: float | None = None,
) -> AsyncGenerator[message.LLMStreamItem]:
    # Track tool calls where args arrive as partial updates.
    partial_args_by_call: dict[str, dict[str, Any]] = {}
    started_tool_calls: dict[str, tuple[str, bytes | None]] = {}  # call_id -> (name, thought_signature)
    continuing_paths_by_call: dict[str, set[str]] = {}
    completed_tool_items: set[str] = set()
    continuing_calls: set[str] = set()
    pending_tail_signatures: list[str] = []
    anonymous_call_id: str | None = None

    def complete_call(call_id: str) -> None:
        name, signature = started_tool_calls[call_id]
        args = partial_args_by_call.get(call_id, {})
        state.append_tool_call(call_id, name, dumps_canonical_json(args))
        encoded_signature = _encode_thought_signature(signature)
        if encoded_signature:
            state.append_thinking_signature(encoded_signature)
        completed_tool_items.add(call_id)

    last_usage_metadata: GenerateContentResponseUsageMetadata | None = None
    metadata_tracker.set_model_name(str(param.model_id))

    progress = StreamProgress[GenerateContentResponse](read_timeout)
    async with progress.events(stream) as stream_events:
        async for chunk in _iter_google_stream_chunks(stream_events):
            log_debug(
                lambda chunk=chunk: debug_json(chunk.model_dump(exclude_none=True)), debug_type=DebugType.LLM_STREAM
            )

            if state.response_id is None:
                state.response_id = chunk.response_id or uuid4().hex

            if chunk.model_version:
                metadata_tracker.set_model_name(chunk.model_version)

            if chunk.usage_metadata is not None:
                last_usage_metadata = chunk.usage_metadata

            feedback = getattr(chunk, "prompt_feedback", None)
            if feedback and feedback.block_reason and feedback.block_reason != "BLOCKED_REASON_UNSPECIFIED":
                state.stop_reason = "error"
                yield message.StreamErrorItem(
                    error=f"Gemini blocked the prompt: {feedback.block_reason}", retryable=False
                )
                break

            candidates = chunk.candidates or []
            candidate0 = candidates[0] if candidates else None
            finish_reason = candidate0.finish_reason if candidate0 else None
            if finish_reason is not None:
                reason = getattr(finish_reason, "name", str(finish_reason))
                state.stop_reason = _map_finish_reason(reason) or state.stop_reason
                if state.stop_reason == "error":
                    yield message.StreamErrorItem(error=f"Gemini stopped the response: {reason}", retryable=False)
                    break
            content = candidate0.content if candidate0 else None
            content_parts = content.parts if content else None
            if not content_parts:
                continue

            for part in content_parts:
                # Handle text parts (both thought and regular text)
                if part.text:
                    text = part.text
                    progress.mark()
                    metadata_tracker.record_token()

                    if part.thought is True:
                        # Thinking text - append and merge with previous ThinkingTextPart
                        state.append_thinking_text(text)
                        # Add ThinkingSignaturePart after thinking text if present
                        if part.thought_signature:
                            encoded_sig = _encode_thought_signature(part.thought_signature)
                            if encoded_sig:
                                state.append_thinking_signature(encoded_sig)
                        yield message.ThinkingTextDelta(content=text, response_id=state.response_id)
                    else:
                        # Regular text - append and merge with previous TextPart
                        state.append_text(text)
                        # Regular text parts can also have thought_signature
                        if part.thought_signature:
                            encoded_sig = _encode_thought_signature(part.thought_signature)
                            if encoded_sig:
                                state.append_thinking_signature(encoded_sig)
                        yield message.AssistantTextDelta(content=text, response_id=state.response_id)
                elif part.text == "" and part.function_call is None:
                    encoded_sig = _encode_thought_signature(part.thought_signature)
                    if encoded_sig:
                        if started_tool_calls.keys() - completed_tool_items:
                            pending_tail_signatures.append(encoded_sig)
                        else:
                            state.append_thinking_signature(encoded_sig, standalone=True)

                # Handle function calls
                function_call = part.function_call
                if function_call is None:
                    continue

                progress.mark()
                metadata_tracker.record_token()
                if anonymous_call_id and function_call.name:
                    pending_name = started_tool_calls[anonymous_call_id][0]
                    if pending_name and pending_name != function_call.name:
                        anonymous_call_id = None
                call_id = function_call.id or anonymous_call_id or uuid4().hex
                if call_id in completed_tool_items:
                    continue
                partial_args = function_call.partial_args
                will_continue = function_call.will_continue
                anonymous_call_id = call_id if not function_call.id and will_continue is True else None

                started = call_id in started_tool_calls
                old_name, old_signature = started_tool_calls.get(call_id, ("", None))
                name = function_call.name or old_name
                thought_signature = part.thought_signature or old_signature
                started_tool_calls[call_id] = (name, thought_signature)

                if not started:
                    yield message.ToolCallStartDelta(response_id=state.response_id, call_id=call_id, name=name)

                if function_call.args is not None:
                    partial_args_by_call[call_id] = dict(function_call.args)
                    continuing_paths_by_call.pop(call_id, None)
                if partial_args is not None:
                    acc = partial_args_by_call.setdefault(call_id, {})
                    continuing_paths = continuing_paths_by_call.setdefault(call_id, set())
                    _merge_partial_args(acc, partial_args, continuing_paths)

                if will_continue is True or continuing_paths_by_call.get(call_id):
                    continuing_calls.add(call_id)
                    continue
                continuing_calls.discard(call_id)
                if not function_call.id or function_call.args is not None or will_continue is False:
                    complete_call(call_id)

    unfinished_calls = bool(continuing_calls)
    if state.stop_reason is None or (state.stop_reason in {"stop", "tool_use"} and unfinished_calls):
        state.stop_reason = "error"
        yield message.StreamErrorItem(
            error="Gemini stream ended before completing the response and its tool calls",
            error_kind="premature_eof",
            retryable=True,
        )
    elif state.stop_reason not in {"error", "aborted"} and not unfinished_calls:
        # An explicit ID can identify a series of argument updates until the terminal frame.
        for call_id in started_tool_calls:
            if call_id not in completed_tool_items:
                complete_call(call_id)
        for signature in pending_tail_signatures:
            state.append_thinking_signature(signature, standalone=True)

    usage = _usage_from_metadata(last_usage_metadata, context_limit=param.context_limit, max_tokens=param.max_tokens)
    if usage is not None:
        metadata_tracker.set_usage(usage)
    metadata_tracker.set_response_id(state.response_id)
    metadata = metadata_tracker.finalize()
    parts = (
        state.get_partial_parts()
        if state.stop_reason in {"error", "aborted"} or unfinished_calls
        else state.assistant_parts
    )
    yield message.AssistantMessage(
        parts=parts,
        response_id=state.response_id,
        usage=metadata,
        stop_reason=state.stop_reason,
    )


class GoogleLLMStream(LLMStreamABC):
    """LLMStream implementation for Google LLM clients."""

    def __init__(
        self,
        stream: AsyncIterator[GenerateContentResponse],
        *,
        param: llm_param.LLMCallParameter,
        metadata_tracker: MetadataTracker,
        state: GoogleStreamStateManager,
        read_timeout: float | None = None,
    ) -> None:
        self._stream = stream
        self._param = param
        self._metadata_tracker = metadata_tracker
        self._state = state
        self._read_timeout = read_timeout
        self._completed = False

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        try:
            async for item in parse_google_stream(
                self._stream,
                param=self._param,
                metadata_tracker=self._metadata_tracker,
                state=self._state,
                read_timeout=self._read_timeout,
            ):
                if isinstance(item, message.AssistantMessage):
                    self._completed = True
                yield item
        except (APIError, httpx.HTTPError, OSError) as e:
            yield provider_exception_item(e, self._state.assistant_parts)
            # Use accumulated parts for potential prefill on retry
            self._metadata_tracker.set_response_id(self._state.response_id)
            yield message.AssistantMessage(
                parts=self._state.get_partial_parts(),
                response_id=self._state.response_id,
                usage=self._metadata_tracker.finalize(),
                stop_reason="error",
            )

    def get_partial_message(self) -> message.AssistantMessage | None:
        if self._completed:
            return None
        return self._state.get_partial_message()


@register(llm_param.LLMClientProtocol.GOOGLE)
class GoogleClient(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter):
        super().__init__(config)
        http_options = build_google_http_options(config.base_url, api_version="v1beta")

        self.client = Client(
            api_key=config.api_key,
            http_options=http_options,
        )

    @classmethod
    @override
    def create(cls, config: llm_param.LLMConfigParameter) -> "LLMClientABC":
        return cls(config)

    @override
    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        param = apply_config_defaults(param, self.get_llm_config())
        metadata_tracker = MetadataTracker(cost_config=self.get_llm_config().cost)

        # History conversion re-encodes images; keep it off the event loop.
        contents = await asyncio.to_thread(convert_history_to_contents, param.input, model_name=str(param.model_id))
        config = _build_config(param)

        if param.session_id:
            if config.http_options is None:
                config.http_options = HttpOptions()
            config.http_options.headers = {"x-session-id": param.session_id}

        log_debug(
            lambda: debug_json(
                {
                    "model": str(param.model_id),
                    "contents": [c.model_dump(exclude_none=True) for c in contents],
                    "config": config.model_dump(exclude_none=True),
                }
            ),
            debug_type=DebugType.LLM_PAYLOAD,
        )

        try:
            stream = await self.client.aio.models.generate_content_stream(
                model=str(param.model_id),
                contents=cast(ContentListUnion, contents),
                config=config,
            )
        except (APIError, httpx.HTTPError, OSError) as e:
            return provider_error_stream(metadata_tracker, provider_exception_item(e))

        state = GoogleStreamStateManager(param_model=str(param.model_id))
        timeout_ms = config.http_options.timeout if config.http_options else None
        return GoogleLLMStream(
            stream,
            param=param,
            metadata_tracker=metadata_tracker,
            state=state,
            read_timeout=timeout_ms / 1000 if timeout_ms is not None else LLM_HTTP_TIMEOUT_TOTAL,
        )
