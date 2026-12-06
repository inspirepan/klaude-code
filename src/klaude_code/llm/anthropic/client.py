import asyncio
import os
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any, Literal, cast, override
from urllib.parse import urlparse

import anthropic
import httpx2
from anthropic import APIError
from anthropic.types.beta import (
    BetaMessageDeltaUsage,
    BetaRawMessageStreamEvent,
    BetaTextBlockParam,
    BetaThinkingConfigAdaptiveParam,
    BetaThinkingConfigEnabledParam,
    BetaUsage,
)
from anthropic.types.beta.beta_input_json_delta import BetaInputJSONDelta
from anthropic.types.beta.beta_raw_content_block_delta_event import BetaRawContentBlockDeltaEvent
from anthropic.types.beta.beta_raw_content_block_start_event import BetaRawContentBlockStartEvent
from anthropic.types.beta.beta_raw_content_block_stop_event import BetaRawContentBlockStopEvent
from anthropic.types.beta.beta_raw_message_delta_event import BetaRawMessageDeltaEvent
from anthropic.types.beta.beta_raw_message_start_event import BetaRawMessageStartEvent
from anthropic.types.beta.beta_signature_delta import BetaSignatureDelta
from anthropic.types.beta.beta_text_delta import BetaTextDelta
from anthropic.types.beta.beta_thinking_block import BetaThinkingBlock
from anthropic.types.beta.beta_thinking_delta import BetaThinkingDelta
from anthropic.types.beta.beta_tool_choice_auto_param import BetaToolChoiceAutoParam
from anthropic.types.beta.beta_tool_use_block import BetaToolUseBlock
from anthropic.types.beta.message_create_params import MessageCreateParamsStreaming

from klaude_code.const import (
    ANTHROPIC_BETA_CONTEXT_MANAGEMENT,
    ANTHROPIC_BETA_INTERLEAVED_THINKING,
    DEFAULT_ANTHROPIC_THINKING_BUDGET_TOKENS,
    DEFAULT_MAX_TOKENS,
    DEFAULT_TEMPERATURE,
)
from klaude_code.llm.anthropic.input import (
    AnthropicRequestTooLargeError,
    convert_history_to_input,
    convert_system_to_input,
    convert_tool_schema,
    enforce_request_byte_limit,
    ephemeral_cache_control,
    request_image_hashes,
)
from klaude_code.llm.client import LLMClientABC, LLMStreamABC
from klaude_code.llm.http import create_httpx2_async_http_client, create_httpx2_http_timeout
from klaude_code.llm.input_common import apply_config_defaults
from klaude_code.llm.registry import register
from klaude_code.llm.stream import (
    ManagedLLMStream,
    StreamProgress,
    append_text_part,
    append_thinking_text_part,
    build_partial_message,
    build_partial_parts,
    error_llm_stream,
    map_stop_reason,
    provider_exception_item,
)
from klaude_code.llm.usage import MetadataTracker
from klaude_code.log import DebugType, debug_json, log_debug
from klaude_code.prompts.messages import CLAUDE_CODE_IDENTITY
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import is_deepseek_model, model_supports_temperature, supports_adaptive_thinking
from klaude_code.protocol.models import StopReason, Usage


def needs_deepseek_empty_thinking_fallback(
    parts: list[message.Part],
    *,
    param: llm_param.LLMCallParameter,
    stop_reason: StopReason | None,
) -> bool:
    """Detect DeepSeek emitting a tool call without a preceding thinking block on the Anthropic API."""
    if stop_reason != "tool_use":
        return False
    if not param.thinking or param.thinking.type == "disabled":
        return False
    if not is_deepseek_model(str(param.model_id)):
        return False
    if any(isinstance(part, message.ThinkingTextPart) for part in parts):
        return False
    return any(isinstance(part, message.ToolCallPart) for part in parts)


def insert_empty_thinking_before_first_tool_call(parts: list[message.Part], *, model_id: str) -> None:
    """Insert an empty ThinkingTextPart immediately before the first tool call."""
    for index, part in enumerate(parts):
        if isinstance(part, message.ToolCallPart):
            parts.insert(index, message.ThinkingTextPart(text="", model_id=model_id))
            return


_ANTHROPIC_STOP_REASON_OVERRIDES: dict[str, StopReason] = {
    "stop_sequence": "stop",
    "content_filter": "error",
    "error": "error",
    "cancelled": "aborted",
    "canceled": "aborted",
    "aborted": "aborted",
}

_ANTHROPIC_USER_AGENT = "klaude-code/2"
_THINKING_DISPLAY_UPDATES_BETA = "thinking-display-updates-2026-08-18"
# Leave room past the wire limit for at least one additional inline image.
_INLINE_IMAGE_HYDRATION_BUDGET_BYTES = 32 * 1024 * 1024

# Event types this parser consumes. Anthropic-compatible gateways may add custom
# frames (e.g. `gateway_cost`); newer SDKs pass those through and construct them as
# the first union variant, which is a BetaRawMessageStartEvent with no message.
_HANDLED_STREAM_EVENT_TYPES = frozenset(
    {
        "message_start",
        "content_block_start",
        "content_block_delta",
        "content_block_stop",
        "message_delta",
    }
)


def _map_anthropic_stop_reason(reason: str) -> StopReason | None:
    return map_stop_reason(reason, _ANTHROPIC_STOP_REASON_OVERRIDES)


class AnthropicStreamStateManager:
    """Manages streaming state for Anthropic API responses.

    Accumulates thinking, content, and tool call parts during streaming
    to support partial message retrieval on cancellation.
    """

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        self.assistant_parts: list[message.Part] = []
        self.response_id: str | None = None
        self._pending_signature: str | None = None
        self._pending_signature_thinking_index: int | None = None
        self.stop_reason: StopReason | None = None

        # Tool call state
        self.current_tool_name: str | None = None
        self.current_tool_call_id: str | None = None
        self.current_tool_inputs: list[str] | None = None

        # Token tracking
        self.input_token: int = 0
        self.cached_token: int = 0
        self.cache_write_token: int = 0
        self.cache_write_1h_token: int = 0

    def update_cache_write_usage(self, usage: BetaUsage | BetaMessageDeltaUsage) -> None:
        reported_total = getattr(usage, "cache_creation_input_tokens", None)
        split = getattr(usage, "cache_creation", None)
        if split is not None:
            # Message deltas may carry the breakdown as an untyped SDK extra.
            split_fields = split if isinstance(split, dict) else split.model_dump()
            one_hour = max(0, split_fields.get("ephemeral_1h_input_tokens") or 0)
            five_minute = max(0, split_fields.get("ephemeral_5m_input_tokens") or 0)
            self.cache_write_1h_token = one_hour
            self.cache_write_token = max(0, reported_total) if reported_total is not None else one_hour + five_minute
        elif reported_total:
            self.cache_write_token = max(0, reported_total)

    def append_thinking_text(self, text: str) -> None:
        """Append thinking text, merging with the previous ThinkingTextPart when possible."""
        index = append_thinking_text_part(self.assistant_parts, text, model_id=self.model_id)
        if index is not None:
            self._pending_signature_thinking_index = index

    def start_thinking_block(self) -> None:
        self.assistant_parts.append(message.ThinkingTextPart(text="", model_id=self.model_id))
        self._pending_signature_thinking_index = len(self.assistant_parts) - 1

    def append_text(self, text: str) -> None:
        """Append assistant text, merging with the previous TextPart when possible."""
        append_text_part(self.assistant_parts, text)

    def set_pending_signature(self, signature: str) -> None:
        if signature:
            self._pending_signature = signature

    def flush_pending_signature(self) -> None:
        """Attach any pending signature to the most recent thinking segment.

        Anthropic's signature is semantically tied to its thinking content. The
        signature delta may arrive slightly after thinking text, so we insert the
        signature part adjacent to the thinking part it signs.
        """

        if not self._pending_signature:
            return
        if self._pending_signature_thinking_index is None:
            # No thinking part seen for this signature; drop it.
            self._pending_signature = None
            return

        insert_at = self._pending_signature_thinking_index + 1
        # Avoid inserting duplicates if flush is called multiple times.
        if insert_at < len(self.assistant_parts) and isinstance(
            self.assistant_parts[insert_at], message.ThinkingSignaturePart
        ):
            self._pending_signature = None
            return

        self.assistant_parts.insert(
            insert_at,
            message.ThinkingSignaturePart(
                signature=self._pending_signature,
                model_id=self.model_id,
                format="anthropic",
            ),
        )

        self._pending_signature = None
        self._pending_signature_thinking_index = None

    def flush_tool_call(self) -> None:
        """Flush current tool call into parts."""
        if self.current_tool_name and self.current_tool_call_id:
            self.assistant_parts.append(
                message.ToolCallPart(
                    call_id=self.current_tool_call_id,
                    tool_name=self.current_tool_name,
                    arguments_json="".join(self.current_tool_inputs) if self.current_tool_inputs else "",
                )
            )
        self.current_tool_name = None
        self.current_tool_call_id = None
        self.current_tool_inputs = None

    def flush_all(self) -> list[message.Part]:
        """Flush all pending content in order and return parts."""
        self.flush_pending_signature()
        self.flush_tool_call()
        return list(self.assistant_parts)

    def get_partial_parts(self) -> list[message.Part]:
        """Get accumulated parts for error/interrupt recovery, excluding tool calls and thinking."""
        return build_partial_parts(self.assistant_parts)

    def get_partial_message(self) -> message.AssistantMessage | None:
        """Build a partial AssistantMessage from accumulated state.

        Flushes all accumulated content and returns the message with
        stop_reason="aborted". Returns None if no content has been accumulated.
        """
        return build_partial_message(self.assistant_parts, response_id=self.response_id)


def supports_thinking_display_updates(base_url: str | None) -> bool:
    """Only the first-party API accepts ``display: "updates"``; Bedrock-backed proxies reject it."""
    if not base_url:
        return True
    return urlparse(base_url).hostname == "api.anthropic.com"


def build_payload(
    param: llm_param.LLMCallParameter,
    *,
    allow_thinking_display_updates: bool = False,
) -> MessageCreateParamsStreaming:
    """Build Anthropic API request parameters."""
    cache_ttl: Literal["5m", "1h"] | None = None
    if param.cache_retention != "none":
        cache_ttl = "1h" if param.cache_retention == "long" else "5m"
    messages = convert_history_to_input(
        param.input,
        param.model_id,
        cache_ttl=cache_ttl,
        inline_payload_budget_bytes=_INLINE_IMAGE_HYDRATION_BUDGET_BYTES,
    )
    tools = convert_tool_schema(param.tools, str(param.model_id))
    system_messages = [msg for msg in param.input if isinstance(msg, message.SystemMessage)]
    system = convert_system_to_input(param.system, system_messages, cache_ttl=cache_ttl)

    # Add identity block at the beginning of the system prompt
    identity_block: BetaTextBlockParam = {
        "type": "text",
        "text": CLAUDE_CODE_IDENTITY,
    }
    if cache_ttl is not None:
        identity_block["cache_control"] = ephemeral_cache_control(cache_ttl)
    system = [identity_block, *system]

    model_id = str(param.model_id)
    is_adaptive = param.thinking is not None and param.thinking.type == "adaptive"
    is_adaptive_builtin = is_adaptive and supports_adaptive_thinking(model_id)

    tool_choice: BetaToolChoiceAutoParam = {
        "type": "auto",
        "disable_parallel_tool_use": False,
    }

    payload: MessageCreateParamsStreaming = {
        "model": model_id,
        "tool_choice": tool_choice,
        "stream": True,
        "max_tokens": param.max_tokens or DEFAULT_MAX_TOKENS,
        "messages": messages,
        "system": system,
        "tools": tools,
    }

    # Newer Opus models reject non-default sampling parameters with 400, and the
    # SDK dropped sampling temperature from its generated types altogether, so
    # it travels as an extra body key that `create()` merges into the request.
    if model_supports_temperature(model_id):
        cast(dict[str, Any], payload)["extra_body"] = {"temperature": param.temperature or DEFAULT_TEMPERATURE}

    # Collect beta flags in one place; assigned to payload at the end.
    # Models with adaptive thinking have interleaved thinking built in.
    betas: list[str] = [] if is_adaptive_builtin else [ANTHROPIC_BETA_INTERLEAVED_THINKING]

    # Thinking config. Enabling thinking also pins all prior thinking blocks via
    # context_management so the prompt cache prefix stays stable across turns;
    # default API behavior clears them beyond the last assistant turn.
    if is_adaptive:
        # Adaptive thinking is only modeled on the beta TypedDict.
        thinking_config: BetaThinkingConfigAdaptiveParam = {"type": "adaptive"}
        # Request displayable thinking summaries from models that support adaptive thinking.
        if is_adaptive_builtin:
            if allow_thinking_display_updates and "opus-5-5" in model_id.lower():
                thinking_config["display"] = "updates"
                betas.append(_THINKING_DISPLAY_UPDATES_BETA)
            else:
                thinking_config["display"] = "summarized"
        payload["thinking"] = thinking_config
    elif param.thinking and param.thinking.type == "enabled":
        payload["thinking"] = BetaThinkingConfigEnabledParam(
            type="enabled",
            budget_tokens=param.thinking.budget_tokens or DEFAULT_ANTHROPIC_THINKING_BUDGET_TOKENS,
        )
    elif param.thinking and param.thinking.type == "disabled":
        cast(dict[str, Any], payload)["thinking"] = {"type": "disabled"}

    if "thinking" in payload and param.thinking and param.thinking.type != "disabled":
        payload["context_management"] = {
            "edits": [{"type": "clear_thinking_20251015", "keep": "all"}],
        }
        betas.append(ANTHROPIC_BETA_CONTEXT_MANAGEMENT)

    if param.effort:
        # Our effort literal is wider than the SDK's TypedDict (xhigh/max accepted at runtime).
        payload["output_config"] = {"effort": cast(Literal["low", "medium", "high"], param.effort)}

    if param.fast_mode:
        # "speed" is a beta payload key not yet modeled by the SDK TypedDict.
        cast(dict[str, Any], payload)["speed"] = "fast"
        betas.append("fast-mode-2026-02-01")

    if betas:
        payload["betas"] = betas

    # The SDK sends betas as a header and merges extra_body into the JSON body.
    body: dict[str, object] = {key: value for key, value in payload.items() if key not in ("betas", "extra_body")}
    body.update(cast(dict[str, Any], payload).get("extra_body", {}))
    if enforce_request_byte_limit(body, messages):
        # With 20 or fewer images, keep the single-image variants stable.
        messages = convert_history_to_input(
            param.input,
            param.model_id,
            cache_ttl=cache_ttl,
            inline_payload_budget_bytes=_INLINE_IMAGE_HYDRATION_BUDGET_BYTES,
            single_image_dimensions=True,
        )
        payload["messages"] = body["messages"] = messages
        enforce_request_byte_limit(body, messages, single_image_dimensions=True)
    return payload


async def parse_anthropic_stream(
    stream: Any,
    param: llm_param.LLMCallParameter,
    metadata_tracker: MetadataTracker,
    state: AnthropicStreamStateManager,
) -> AsyncGenerator[message.LLMStreamItem]:
    """Parse Anthropic beta messages stream and yield stream items.

    The state parameter allows external access to accumulated content
    for cancellation scenarios.
    """
    progress = StreamProgress[BetaRawMessageStreamEvent]()
    terminal_received = False
    async with progress.events(await stream) as stream_events:
        async for event in stream_events:
            log_debug(
                f"[{event.type}]",
                lambda event=event: event.model_dump_json(exclude_none=True),
                debug_type=DebugType.LLM_STREAM,
            )
            if event.type == "message_stop":
                terminal_received = True
                break
            if getattr(event, "type", None) not in _HANDLED_STREAM_EVENT_TYPES:
                continue
            match event:
                case BetaRawMessageStartEvent() as event if getattr(event, "message", None) is not None:
                    start_message = event.message
                    state.response_id = start_message.id
                    start_usage = getattr(start_message, "usage", None)
                    if start_usage is not None:
                        state.cached_token = start_usage.cache_read_input_tokens or 0
                        state.update_cache_write_usage(start_usage)
                        state.input_token = start_usage.input_tokens or 0
                case BetaRawContentBlockDeltaEvent() as event:
                    match event.delta:
                        case BetaThinkingDelta() as delta:
                            if delta.thinking:
                                progress.mark()
                                metadata_tracker.record_token()
                                state.append_thinking_text(delta.thinking)
                                yield message.ThinkingTextDelta(
                                    content=delta.thinking,
                                    response_id=state.response_id,
                                )
                        case BetaSignatureDelta() as delta:
                            if delta.signature:
                                progress.mark()
                                state.set_pending_signature(delta.signature)
                        case BetaTextDelta() as delta:
                            if delta.text:
                                progress.mark()
                                metadata_tracker.record_token()
                                state.flush_pending_signature()
                                state.append_text(delta.text)
                                yield message.AssistantTextDelta(
                                    content=delta.text,
                                    response_id=state.response_id,
                                )
                        case BetaInputJSONDelta() as delta:
                            if state.current_tool_inputs is not None and delta.partial_json:
                                progress.mark()
                                metadata_tracker.record_token()
                                state.current_tool_inputs.append(delta.partial_json)
                        case _:
                            pass
                case BetaRawContentBlockStartEvent() as event:
                    match event.content_block:
                        case BetaThinkingBlock():
                            state.start_thinking_block()
                        case BetaToolUseBlock() as block:
                            progress.mark()
                            metadata_tracker.record_token()
                            state.flush_pending_signature()
                            yield message.ToolCallStartDelta(
                                response_id=state.response_id,
                                call_id=block.id,
                                name=block.name,
                            )
                            state.current_tool_name = block.name
                            state.current_tool_call_id = block.id
                            state.current_tool_inputs = []
                        case _:
                            pass
                case BetaRawContentBlockStopEvent():
                    state.flush_pending_signature()
                    if state.current_tool_name and state.current_tool_call_id:
                        metadata_tracker.record_token()
                        state.flush_tool_call()
                case BetaRawMessageDeltaEvent() as event:
                    # Some proxies (e.g. Bedrock-backed) send zero usage in message_start
                    # and only populate real token counts in message_delta. Override
                    # state values when delta carries non-None fields.
                    delta_input = getattr(event.usage, "input_tokens", None)
                    if delta_input:
                        state.input_token = delta_input
                    delta_cached = getattr(event.usage, "cache_read_input_tokens", None)
                    if delta_cached:
                        state.cached_token = delta_cached
                    state.update_cache_write_usage(event.usage)
                    total_input = state.input_token + state.cached_token + state.cache_write_token
                    metadata_tracker.set_usage(
                        Usage(
                            input_tokens=total_input,
                            output_tokens=event.usage.output_tokens,
                            cached_tokens=state.cached_token,
                            cache_write_tokens=state.cache_write_token,
                            cache_write_1h_tokens=min(state.cache_write_1h_token, state.cache_write_token),
                            context_size=total_input + event.usage.output_tokens,
                            context_limit=param.context_limit,
                            max_tokens=param.max_tokens,
                        )
                    )
                    raw_stop_reason = event.delta.stop_reason
                    if isinstance(raw_stop_reason, str):
                        state.stop_reason = _map_anthropic_stop_reason(raw_stop_reason)
                case _:
                    pass

    if not terminal_received:
        yield message.StreamErrorItem(
            error="Anthropic stream ended before message_stop",
            error_kind="premature_eof",
            retryable=True,
            had_reasoning=any(isinstance(part, message.ThinkingTextPart) for part in state.assistant_parts),
        )
        return

    parts = state.flush_all()
    if needs_deepseek_empty_thinking_fallback(parts, param=param, stop_reason=state.stop_reason):
        insert_empty_thinking_before_first_tool_call(parts, model_id=str(param.model_id))
    if parts:
        metadata_tracker.record_token()
    metadata_tracker.set_model_name(str(param.model_id))
    metadata_tracker.set_response_id(state.response_id)
    metadata = metadata_tracker.finalize()
    yield message.AssistantMessage(
        parts=parts,
        response_id=state.response_id,
        usage=metadata,
        stop_reason=state.stop_reason,
    )


class AnthropicLLMStream(ManagedLLMStream):
    """LLMStream implementation for Anthropic-compatible clients."""

    def __init__(
        self,
        stream: Any,
        *,
        param: llm_param.LLMCallParameter,
        metadata_tracker: MetadataTracker,
    ) -> None:
        self._stream = stream
        self._param = param
        self._metadata_tracker = metadata_tracker
        self._state = AnthropicStreamStateManager(model_id=str(param.model_id))
        super().__init__(self._state)

    async def _iter_items(self) -> AsyncGenerator[message.LLMStreamItem]:
        try:
            async with aclosing(
                parse_anthropic_stream(
                    self._stream,
                    self._param,
                    self._metadata_tracker,
                    self._state,
                )
            ) as items:
                async for item in items:
                    yield item
        except (anthropic.AnthropicError, httpx2.HTTPError, OSError) as e:
            yield provider_exception_item(e, self._state.assistant_parts)
            self._metadata_tracker.set_model_name(str(self._param.model_id))
            self._metadata_tracker.set_response_id(self._state.response_id)
            metadata = self._metadata_tracker.finalize()
            # Use accumulated parts for potential prefill on retry
            self._state.flush_all()
            yield message.AssistantMessage(
                parts=self._state.get_partial_parts(),
                response_id=self._state.response_id,
                usage=metadata,
                stop_reason="error",
            )


@register(llm_param.LLMClientProtocol.ANTHROPIC)
class AnthropicClient(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter):
        super().__init__(config)
        # Remove ANTHROPIC_AUTH_TOKEN env var to prevent anthropic SDK from adding
        # Authorization: Bearer header that may conflict with third-party APIs
        # (e.g., deepseek, moonshot) that use Authorization header for authentication.
        # The API key will be sent via X-Api-Key header instead.
        saved_auth_token = os.environ.pop("ANTHROPIC_AUTH_TOKEN", None)
        try:
            client = anthropic.AsyncAnthropic(
                api_key=config.api_key,
                base_url=config.base_url,
                default_headers={"User-Agent": _ANTHROPIC_USER_AGENT},
                timeout=create_httpx2_http_timeout(),
                max_retries=0,
                http_client=create_httpx2_async_http_client(),
            )
        finally:
            if saved_auth_token is not None:
                os.environ["ANTHROPIC_AUTH_TOKEN"] = saved_auth_token
        self.client: anthropic.AsyncAnthropic = client

    @override
    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        param = apply_config_defaults(param, self.get_llm_config())

        metadata_tracker = MetadataTracker(cost_config=self.get_llm_config().cost)

        # Payload building re-reads and base64-encodes every history image;
        # keep that CPU/disk work off the event loop.
        try:
            payload = await asyncio.to_thread(
                build_payload,
                param,
                allow_thinking_display_updates=supports_thinking_display_updates(self.get_llm_config().base_url),
            )
        except AnthropicRequestTooLargeError as e:
            return error_llm_stream(
                metadata_tracker,
                error=message.StreamErrorItem(error=str(e), error_kind="invalid_request", retryable=False),
            )

        log_debug(
            lambda: debug_json(payload),
            debug_type=DebugType.LLM_PAYLOAD,
        )

        extra_headers: dict[str, str] = {}
        if param.session_id:
            extra_headers["x-session-id"] = param.session_id
        if param.before_dispatch is not None:
            param.before_dispatch()

        try:
            stream = self.client.beta.messages.create(
                **payload,
                extra_headers=extra_headers,
            )
            llm_stream = AnthropicLLMStream(stream, param=param, metadata_tracker=metadata_tracker)
            llm_stream.request_image_hashes = request_image_hashes(payload["messages"])
            return llm_stream
        except (APIError, httpx2.HTTPError) as e:
            return error_llm_stream(metadata_tracker, error=provider_exception_item(e))
