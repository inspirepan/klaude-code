import asyncio
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from uuid import UUID

import httpx
import pytest

from klaude_code.llm.openai_compatible.client import OpenAICompatibleClient
from klaude_code.llm.openai_responses.client import ResponsesClient
from klaude_code.llm.openrouter.client import OpenRouterClient
from klaude_code.protocol import llm_param, message


@pytest.mark.parametrize(
    ("client_class", "protocol", "client_module"),
    [
        (OpenAICompatibleClient, llm_param.LLMClientProtocol.OPENAI, "openai_compatible"),
        (ResponsesClient, llm_param.LLMClientProtocol.RESPONSES, "openai_responses"),
        (OpenRouterClient, llm_param.LLMClientProtocol.OPENROUTER, "openrouter"),
    ],
)
@pytest.mark.parametrize(
    ("status", "kind", "retryable", "retry_after"),
    [
        (400, "invalid_request", False, None),
        (401, "auth", False, None),
        (429, "rate_limit", True, "120"),
        (503, "server", True, "http-date"),
        (503, "server", True, "invalid"),
    ],
)
def test_http_errors_preserve_status_and_retry_after(
    monkeypatch: pytest.MonkeyPatch,
    client_class: type[OpenAICompatibleClient] | type[ResponsesClient] | type[OpenRouterClient],
    protocol: llm_param.LLMClientProtocol,
    client_module: str,
    status: int,
    kind: str,
    retryable: bool,
    retry_after: str | None,
) -> None:
    requests = 0

    def handle(_: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        value = (
            format_datetime(datetime.now(UTC) + timedelta(seconds=40), usegmt=True)
            if retry_after == "http-date"
            else retry_after
        )
        return httpx.Response(
            status,
            headers={"Retry-After": value} if value else {},
            json={"error": {"message": "test failure"}},
        )

    async def run() -> message.StreamErrorItem:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            monkeypatch.setattr(f"klaude_code.llm.{client_module}.client.create_async_http_client", lambda: http_client)
            client = client_class(
                llm_param.LLMConfigParameter(protocol=protocol, model_id="test-model", api_key="test-key")
            )
            stream = await client.call(
                llm_param.LLMCallParameter(input=[message.UserMessage(parts=[message.TextPart(text="hi")])])
            )
            return next(item for item in [item async for item in stream] if isinstance(item, message.StreamErrorItem))

    error = asyncio.run(run())
    assert requests == 1
    assert (error.status_code, error.error_kind, error.retryable) == (status, kind, retryable)
    if retry_after == "120":
        assert error.retry_after_s == 60
    elif retry_after == "http-date":
        assert error.retry_after_s is not None and 35 < error.retry_after_s <= 40
    else:
        assert error.retry_after_s is None


@pytest.mark.parametrize(
    ("client_class", "protocol", "provider_name", "client_module"),
    [
        (OpenAICompatibleClient, llm_param.LLMClientProtocol.OPENAI, "opencode-go", "openai_compatible"),
        (ResponsesClient, llm_param.LLMClientProtocol.RESPONSES, "opencode-go-responses", "openai_responses"),
        (OpenAICompatibleClient, llm_param.LLMClientProtocol.OPENAI, "other-provider", "openai_compatible"),
        (ResponsesClient, llm_param.LLMClientProtocol.RESPONSES, "other-provider", "openai_responses"),
    ],
)
@pytest.mark.parametrize("session_id", ["test-session", None, ""])
def test_session_headers(
    monkeypatch: pytest.MonkeyPatch,
    client_class: type[OpenAICompatibleClient] | type[ResponsesClient],
    protocol: llm_param.LLMClientProtocol,
    provider_name: str,
    client_module: str,
    session_id: str | None,
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content='data: {"id":"test","choices":[{"index":0,"delta":{"content":"OK"},'
            '"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n',
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            monkeypatch.setattr(f"klaude_code.llm.{client_module}.client.create_async_http_client", lambda: http_client)
            client = client_class(
                llm_param.LLMConfigParameter(
                    provider_name=provider_name,
                    protocol=protocol,
                    model_id="deepseek-flash",
                    api_key="test-key",
                )
            )
            try:
                param = llm_param.LLMCallParameter(
                    input=[message.UserMessage(parts=[message.TextPart(text="hi")])], session_id=session_id
                )
                for _ in range(2):
                    stream = await client.call(param)
                    if protocol == llm_param.LLMClientProtocol.OPENAI:
                        items = [item async for item in stream]
                        assert isinstance(items[-1], message.AssistantMessage)
                        assert items[-1].stop_reason == "stop"
                assert param.session_id == session_id
            finally:
                await client.client.close()

    asyncio.run(run())
    assert len(requests) == 2
    for request in requests:
        assert request.headers.get("x-session-id") == (session_id or None)
        opencode_session = request.headers.get("x-opencode-session")
        if provider_name == "other-provider":
            assert opencode_session is None
        elif session_id:
            assert opencode_session == session_id
        else:
            assert opencode_session is not None
            assert UUID(opencode_session).version == 4
    if provider_name != "other-provider" and not session_id:
        assert requests[0].headers["x-opencode-session"] != requests[1].headers["x-opencode-session"]


def test_openrouter_uses_the_gemini_4_read_timeout_for_stream_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    deadlines: list[float] = []
    original_timeout_at = asyncio.timeout_at

    def record_deadline(deadline: float | None) -> asyncio.Timeout:
        assert deadline is not None
        deadlines.append(deadline - asyncio.get_running_loop().time())
        return original_timeout_at(deadline)

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.extensions["timeout"]["read"] == 1_200
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content='data: {"id":"test","choices":[{"index":0,"delta":{"content":"OK"},"finish_reason":"stop"}]}\n\n'
            "data: [DONE]\n\n",
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            monkeypatch.setattr("klaude_code.llm.openrouter.client.create_async_http_client", lambda: http_client)
            client = OpenRouterClient(
                llm_param.LLMConfigParameter(
                    protocol=llm_param.LLMClientProtocol.OPENROUTER, model_id="google/gemini-4-neon", api_key="test-key"
                )
            )
            stream = await client.call(
                llm_param.LLMCallParameter(input=[message.UserMessage(parts=message.text_parts_from_str("hello"))])
            )
            assert [item.content async for item in stream if isinstance(item, message.AssistantTextDelta)] == ["OK"]

    monkeypatch.setattr(asyncio, "timeout_at", record_deadline)
    asyncio.run(run())
    assert deadlines and all(1_199 < deadline <= 1_200 for deadline in deadlines)
