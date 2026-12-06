from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from types import SimpleNamespace
from typing import Any, cast

import anthropic
import httpx
import httpx2
import pytest
from google.genai.errors import APIError as GoogleAPIError
from openai._models import construct_type_unchecked
from openai.types import responses

from klaude_code.llm import stream as llm_stream
from klaude_code.llm.anthropic.client import AnthropicLLMStream
from klaude_code.llm.bedrock_anthropic import client as bedrock_client_module
from klaude_code.llm.bedrock_anthropic.client import BedrockLLMStream
from klaude_code.llm.google.client import GoogleLLMStream, GoogleStreamStateManager
from klaude_code.llm.openai_compatible.stream import OpenAILLMStream
from klaude_code.llm.openai_responses.client import ResponsesLLMStream
from klaude_code.llm.usage import MetadataTracker
from klaude_code.protocol import llm_param, message


class _AwaitableOf:
    def __init__(self, iterator: AsyncIterator[object]) -> None:
        self._iterator = iterator

    def __await__(self):
        async def _coro() -> AsyncIterator[object]:
            return self._iterator

        return _coro().__await__()


def _httpx_remote_protocol_error() -> httpx.RemoteProtocolError:
    return httpx.RemoteProtocolError(
        "peer closed connection without sending complete message body (incomplete chunked read)",
        request=None,
    )


def _httpx2_remote_protocol_error() -> httpx2.RemoteProtocolError:
    """Transport errors on the anthropic path are httpx2's, not httpx's."""
    return httpx2.RemoteProtocolError(
        "peer closed connection without sending complete message body (incomplete chunked read)",
        request=None,
    )


class _RemoteProtocolErrorAsyncIterator:
    def __init__(self, make_error: Callable[[], Exception] = _httpx_remote_protocol_error) -> None:
        self._make_error = make_error

    def __aiter__(self) -> _RemoteProtocolErrorAsyncIterator:
        return self

    async def __anext__(self) -> object:
        raise self._make_error()


class _AwaitRaisesRemoteProtocolError:
    def __await__(self):
        async def _coro() -> AsyncIterator[object]:
            raise _httpx2_remote_protocol_error()

        return _coro().__await__()


class _ImportErrorAsyncIterator:
    def __aiter__(self) -> _ImportErrorAsyncIterator:
        return self

    async def __anext__(self) -> object:
        raise ImportError("python-socks is required to use a SOCKS proxy")


class _ConnectionResetAsyncIterator:
    def __aiter__(self) -> _ConnectionResetAsyncIterator:
        return self

    async def __anext__(self) -> object:
        raise ConnectionResetError("connection reset by peer")


class _ListAsyncIterator:
    def __init__(self, items: list[object]) -> None:
        self._items = items
        self._index = 0

    def __aiter__(self) -> _ListAsyncIterator:
        return self

    async def __anext__(self) -> object:
        if self._index >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._index]
        self._index += 1
        return item


class _SyncExceptionIterator:
    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    def __iter__(self) -> _SyncExceptionIterator:
        return self

    def __next__(self) -> object:
        raise self._exc


def _basic_call_param(*, model_id: str) -> llm_param.LLMCallParameter:
    return llm_param.LLMCallParameter(
        input=[message.UserMessage(parts=[message.TextPart(text="hi")])],
        model_id=model_id,
        session_id="test-session",
        tools=[],
    )


def _collect_stream(stream: object) -> list[message.LLMStreamItem]:
    async def _collect() -> list[message.LLMStreamItem]:
        items: list[message.LLMStreamItem] = []
        iterator = cast(AsyncIterator[message.LLMStreamItem], stream)
        async for item in iterator:
            items.append(item)
        return items

    return asyncio.run(_collect())


def test_anthropic_stream_remote_protocol_error_becomes_stream_error_item() -> None:
    param = _basic_call_param(model_id="claude-3-5-sonnet")
    stream = AnthropicLLMStream(
        _AwaitableOf(_RemoteProtocolErrorAsyncIterator(_httpx2_remote_protocol_error)),
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    assert any(isinstance(item, message.StreamErrorItem) for item in items)
    assert any(isinstance(item, message.AssistantMessage) for item in items)


def test_anthropic_stream_error_while_awaiting_stream_is_captured() -> None:
    param = _basic_call_param(model_id="claude-3-5-sonnet")
    stream = AnthropicLLMStream(
        _AwaitRaisesRemoteProtocolError(),
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    error_items = [item for item in items if isinstance(item, message.StreamErrorItem)]
    assert error_items
    assert "RemoteProtocolError" in error_items[0].error


def test_anthropic_stream_classifies_rate_limit() -> None:
    upstream = anthropic.RateLimitError(
        "rate limited",
        response=httpx2.Response(
            429, headers={"Retry-After": "3"}, request=httpx2.Request("POST", "https://test.invalid")
        ),
        body={"type": "rate_limit_error"},
    )
    stream = AnthropicLLMStream(
        _AwaitableOf(_RemoteProtocolErrorAsyncIterator(lambda: upstream)),
        param=_basic_call_param(model_id="claude-sonnet"),
        metadata_tracker=MetadataTracker(),
    )
    error = next(item for item in _collect_stream(stream) if isinstance(item, message.StreamErrorItem))
    assert (error.status_code, error.error_kind, error.retryable, error.retry_after_s) == (429, "rate_limit", True, 3)


def test_google_stream_classifies_service_unavailable() -> None:
    upstream = GoogleAPIError(
        503,
        {"error": {"message": "try later"}},
        response=httpx.Response(503, headers={"Retry-After": "10"}),
    )
    stream = GoogleLLMStream(
        cast(Any, _RemoteProtocolErrorAsyncIterator(lambda: upstream)),
        param=_basic_call_param(model_id="gemini-2.5-pro"),
        metadata_tracker=MetadataTracker(),
        state=GoogleStreamStateManager("gemini-2.5-pro"),
    )
    error = next(item for item in _collect_stream(stream) if isinstance(item, message.StreamErrorItem))
    assert (error.status_code, error.error_kind, error.retryable, error.retry_after_s) == (503, "server", True, 10)


def test_openai_compatible_stream_remote_protocol_error_becomes_stream_error_item() -> None:
    param = _basic_call_param(model_id="gpt-4.1-mini")
    stream = OpenAILLMStream(
        cast(Any, _RemoteProtocolErrorAsyncIterator()),
        param=param,
        metadata_tracker=MetadataTracker(),
        on_event=None,
    )

    items = _collect_stream(stream)
    assert any(isinstance(item, message.StreamErrorItem) for item in items)
    assert any(isinstance(item, message.AssistantMessage) for item in items)


def test_reasoning_then_keepalives_hits_idle_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(llm_stream, "LLM_HTTP_TIMEOUT_READ", 0.05)
    param = _basic_call_param(model_id="gpt-5")
    pings = 0
    closed = False

    async def frames() -> AsyncGenerator[object]:
        nonlocal pings, closed
        try:
            yield SimpleNamespace(
                id="r1", choices=[SimpleNamespace(delta=SimpleNamespace(reasoning_content="Thinking."))]
            )
            while True:
                await asyncio.sleep(0.001)
                pings += 1
                yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content=""))])
        finally:
            closed = True

    async def collect() -> list[message.LLMStreamItem]:
        stream = OpenAILLMStream(
            cast(Any, frames()),
            param=param,
            metadata_tracker=MetadataTracker(),
        )
        async with asyncio.timeout(1):
            return [item async for item in stream]

    items = asyncio.run(collect())
    assert pings > 1
    assert closed
    assert [item.content for item in items if isinstance(item, message.ThinkingTextDelta)] == ["Thinking."]
    errors = [item for item in items if isinstance(item, message.StreamErrorItem)]
    assert [(item.error_kind, item.had_reasoning, item.retryable) for item in errors] == [("timeout", True, True)]


def test_responses_stream_remote_protocol_error_becomes_stream_error_item() -> None:
    param = _basic_call_param(model_id="gpt-4.1-mini")
    stream = ResponsesLLMStream(
        cast(Any, _RemoteProtocolErrorAsyncIterator()),
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    assert any(isinstance(item, message.StreamErrorItem) for item in items)
    assert any(isinstance(item, message.AssistantMessage) for item in items)


def test_responses_stream_websocket_error_event_becomes_stream_error_item() -> None:
    event = cast(
        responses.ResponseStreamEvent,
        construct_type_unchecked(
            value={
                "type": "error",
                "status": 400,
                "error": {
                    "code": "previous_response_not_found",
                    "message": "Previous response with id 'resp_abc' not found.",
                    "param": "previous_response_id",
                },
            },
            type_=cast(Any, responses.ResponseStreamEvent),
        ),
    )
    param = _basic_call_param(model_id="gpt-4.1-mini")
    stream = ResponsesLLMStream(
        cast(Any, _ListAsyncIterator([event])),
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    error_items = [item for item in items if isinstance(item, message.StreamErrorItem)]
    assert error_items
    assert "previous_response_not_found" in error_items[0].error


def test_responses_stream_import_error_becomes_stream_error_item() -> None:
    param = _basic_call_param(model_id="gpt-4.1-mini")
    stream = ResponsesLLMStream(
        cast(Any, _ImportErrorAsyncIterator()),
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    error_items = [item for item in items if isinstance(item, message.StreamErrorItem)]
    assert error_items
    assert "python-socks is required" in error_items[0].error


def test_responses_stream_connection_reset_becomes_stream_error_item() -> None:
    param = _basic_call_param(model_id="gpt-4.1-mini")
    stream = ResponsesLLMStream(
        cast(Any, _ConnectionResetAsyncIterator()),
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    error_items = [item for item in items if isinstance(item, message.StreamErrorItem)]
    assert error_items
    assert "ConnectionResetError" in error_items[0].error
    assert any(isinstance(item, message.AssistantMessage) for item in items)


def test_bedrock_stream_urllib3_error_becomes_stream_error_item(monkeypatch: pytest.MonkeyPatch) -> None:
    class _TestProtocolError(Exception):
        pass

    monkeypatch.setattr(bedrock_client_module, "_Urllib3HTTPErrorType", _TestProtocolError)

    param = _basic_call_param(model_id="anthropic.claude-sonnet-4-6")
    stream = BedrockLLMStream(
        {"stream": _SyncExceptionIterator(_TestProtocolError("Response ended prematurely"))},
        param=param,
        metadata_tracker=MetadataTracker(),
    )

    items = _collect_stream(stream)
    error_items = [item for item in items if isinstance(item, message.StreamErrorItem)]
    assert error_items
    assert "_TestProtocolError" in error_items[0].error
    assert "Response ended prematurely" in error_items[0].error
    assert any(isinstance(item, message.AssistantMessage) for item in items)


def test_responses_stream_aclose_closes_underlying_stream_immediately() -> None:
    closed = False

    class _ClosableErrorStream:
        def __aiter__(self) -> AsyncIterator[object]:
            return self

        async def __anext__(self) -> object:
            raise ConnectionResetError("boom")

        async def close(self) -> None:
            nonlocal closed
            closed = True

    async def _run() -> None:
        stream = ResponsesLLMStream(
            cast(Any, _ClosableErrorStream()),
            param=_basic_call_param(model_id="gpt-4.1-mini"),
            metadata_tracker=MetadataTracker(),
        )
        agen = stream.__aiter__()
        first = await anext(agen)
        assert isinstance(first, message.StreamErrorItem)
        await agen.aclose()
        assert closed is True

    asyncio.run(_run())
