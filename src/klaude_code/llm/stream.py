"""Cross-provider LLM stream primitives, error classification, and part accumulation."""

from __future__ import annotations

import asyncio
from abc import abstractmethod
from collections.abc import AsyncGenerator, AsyncIterable, AsyncIterator, MutableSequence
from contextlib import aclosing, asynccontextmanager
from typing import Protocol

from klaude_code.const import LLM_HTTP_TIMEOUT_READ
from klaude_code.llm.client import LLMStreamABC
from klaude_code.llm.usage import MetadataTracker
from klaude_code.protocol import message
from klaude_code.protocol.models import StopReason

# Reasons shared across the Anthropic, Bedrock and Google clients.
_COMMON_STOP_REASON_MAP: dict[str, StopReason] = {
    "end_turn": "stop",
    "max_tokens": "length",
    "tool_use": "tool_use",
}


def map_stop_reason(raw: str, overrides: dict[str, StopReason] | None = None) -> StopReason | None:
    """Map a provider stop reason, applying per-provider overrides over the common map."""
    mapping = _COMMON_STOP_REASON_MAP if not overrides else {**_COMMON_STOP_REASON_MAP, **overrides}
    return mapping.get(raw)


def append_text_part(
    parts: MutableSequence[message.Part],
    text: str,
    *,
    phase: message.AssistantPhase | None = None,
) -> int | None:
    if not text:
        return None

    if parts:
        last = parts[-1]
        if isinstance(last, message.TextPart) and last.phase == phase:
            parts[-1] = message.TextPart(text=last.text + text, phase=phase)
            return len(parts) - 1

    parts.append(message.TextPart(text=text, phase=phase))
    return len(parts) - 1


def append_thinking_text_part(
    parts: MutableSequence[message.Part],
    text: str,
    *,
    model_id: str,
    reasoning_field: str | None = None,
    reasoning_format: str | None = None,
    reasoning_id: str | None = None,
    force_new: bool = False,
) -> int | None:
    if not text:
        return None

    if not force_new and parts:
        last = parts[-1]
        if isinstance(last, message.ThinkingTextPart):
            parts[-1] = message.ThinkingTextPart(
                text=last.text + text,
                model_id=model_id,
                reasoning_field=reasoning_field or last.reasoning_field,
                format=reasoning_format or last.format,
                id=reasoning_id or last.id,
                duration_s=last.duration_s,
            )
            return len(parts) - 1

    parts.append(
        message.ThinkingTextPart(
            text=text,
            model_id=model_id,
            reasoning_field=reasoning_field,
            format=reasoning_format,
            id=reasoning_id,
        )
    )
    return len(parts) - 1


def build_partial_parts(parts: list[message.Part]) -> list[message.Part]:
    """Build parts for error/interrupt recovery, keeping only plain text content."""
    return [
        p
        for p in parts
        if not isinstance(p, (message.ToolCallPart, message.ThinkingTextPart, message.ThinkingSignaturePart))
    ]


def build_partial_message(
    parts: list[message.Part],
    *,
    response_id: str | None,
    phase: message.AssistantPhase | None = None,
) -> message.AssistantMessage | None:
    partial_parts = build_partial_parts(parts)
    if not partial_parts:
        return None
    return message.AssistantMessage(
        parts=partial_parts,
        response_id=response_id,
        phase=phase,
        stop_reason="aborted",
    )


class StreamProgress[T]:
    """Bound the time between meaningful provider events."""

    def __init__(self, read_timeout: float | None = None) -> None:
        self._read_timeout = LLM_HTTP_TIMEOUT_READ if read_timeout is None else read_timeout
        self._deadline = 0.0

    def mark(self) -> None:
        self._deadline = asyncio.get_running_loop().time() + self._read_timeout

    @asynccontextmanager
    async def events(self, stream: AsyncIterable[T]) -> AsyncIterator[AsyncIterator[T]]:
        iterator = aiter(stream)
        self.mark()
        try:
            async with aclosing(self._read(iterator)) as reader:
                yield reader
        finally:
            close = getattr(stream, "close", None) or getattr(iterator, "aclose", None)
            if close is not None:
                await close()

    async def _read(self, iterator: AsyncIterator[T]) -> AsyncGenerator[T]:
        while True:
            try:
                if asyncio.get_running_loop().time() >= self._deadline:
                    raise TimeoutError
                async with asyncio.timeout_at(self._deadline):
                    event = await anext(iterator)
            except StopAsyncIteration:
                return
            except TimeoutError as exc:
                raise TimeoutError(f"No stream progress for {self._read_timeout:g}s") from exc
            yield event


def provider_exception_item(exc: Exception, parts: list[message.Part] | None = None) -> message.StreamErrorItem:
    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None) or getattr(response, "status_code", None) or getattr(exc, "code", None)
    body = getattr(exc, "body", None)
    code = getattr(exc, "code", None)
    if not isinstance(code, str) and isinstance(body, dict):
        nested = body.get("error")
        details = nested if isinstance(nested, dict) else body
        code = details.get("code") or details.get("type")
    headers = getattr(response, "headers", None)
    error_text = f"{type(exc).__name__} {exc!s}"
    if headers is not None:
        req_id = headers.get("x-request-id") or headers.get("x-oai-request-id")
        if req_id and req_id not in error_text:
            error_text = f"{error_text} [request_id={req_id}]"
    error = message.StreamErrorItem.from_provider_error(
        error_text,
        status_code=status if isinstance(status, int) else None,
        code=code if isinstance(code, str) else None,
        retry_after=headers.get("retry-after") if headers is not None else None,
        had_reasoning=any(
            isinstance(part, message.ThinkingSignaturePart)
            or (isinstance(part, message.ThinkingTextPart) and bool(part.text))
            for part in parts or ()
        ),
    )
    if error.error_kind is None:
        classes = {cls.__name__ for cls in type(exc).__mro__}
        if classes & {"TimeoutError", "TimeoutException", "APITimeoutError"}:
            error.error_kind, error.retryable = "timeout", True
        elif classes & {"ConnectionError", "TransportError", "APIConnectionError", "gaierror"}:
            error.error_kind, error.retryable = "connection", True
    return error


def error_stream_items(
    metadata_tracker: MetadataTracker,
    *,
    error: str | message.StreamErrorItem,
    response_id: str | None = None,
) -> list[message.LLMStreamItem]:
    if response_id is not None:
        metadata_tracker.set_response_id(response_id)
    metadata = metadata_tracker.finalize()
    error_item = error if isinstance(error, message.StreamErrorItem) else message.StreamErrorItem(error=error)
    return [
        error_item,
        message.AssistantMessage(parts=[], response_id=response_id, usage=metadata, stop_reason="error"),
    ]


class ErrorLLMStream(LLMStreamABC):
    """LLMStream implementation for error scenarios."""

    def __init__(self, items: list[message.LLMStreamItem]) -> None:
        self._items = list(items)

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        for item in self._items:
            yield item

    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


def error_llm_stream(
    metadata_tracker: MetadataTracker,
    *,
    error: str | message.StreamErrorItem,
    response_id: str | None = None,
) -> ErrorLLMStream:
    """Create an LLMStream that yields a structured or plain error item and terminal AssistantMessage."""
    return ErrorLLMStream(error_stream_items(metadata_tracker, error=error, response_id=response_id))


class _PartialMessageProvider(Protocol):
    def get_partial_message(self) -> message.AssistantMessage | None: ...


class ManagedLLMStream(LLMStreamABC):
    """Base LLMStream tracking completion and delegating partial-message extraction to stream state."""

    def __init__(self, state: _PartialMessageProvider) -> None:
        self._partial_state = state
        self._completed = False

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    @abstractmethod
    def _iter_items(self) -> AsyncGenerator[message.LLMStreamItem]: ...

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        async with aclosing(self._iter_items()) as items:
            async for item in items:
                if isinstance(item, message.AssistantMessage):
                    self._completed = True
                yield item

    def get_partial_message(self) -> message.AssistantMessage | None:
        if self._completed:
            return None
        return self._partial_state.get_partial_message()
