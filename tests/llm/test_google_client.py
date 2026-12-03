from __future__ import annotations

import asyncio
import warnings
from types import SimpleNamespace
from typing import Any

import pytest
from google.genai.types import GenerateContentResponse

from klaude_code.const import LLM_HTTP_TIMEOUT_TOTAL
from klaude_code.llm.google.client import GoogleClient, GoogleStreamStateManager, _build_config, parse_google_stream
from klaude_code.llm.usage import MetadataTracker
from klaude_code.protocol import llm_param, message


@pytest.mark.parametrize("model_id", ["gemini-3.8-flash", "gemini-2.5-pro"])
def test_legacy_google_config_keeps_budget_minimal_and_temperature(model_id: str) -> None:
    config = _build_config(
        llm_param.LLMCallParameter(
            model_id=model_id,
            input=[],
            temperature=0.2,
            thinking=llm_param.Thinking(reasoning_effort="minimal", budget_tokens=1024),
        )
    )
    assert config.temperature == 0.2
    assert config.http_options is None
    assert config.thinking_config is not None
    assert config.thinking_config.model_dump(exclude_none=True) == {
        "include_thoughts": True,
        "thinking_budget": 1024,
        "thinking_level": "MINIMAL",
    }


def test_google_client_sets_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["client_kwargs"] = kwargs

    monkeypatch.setattr("klaude_code.llm.google.client.Client", _FakeClient)

    config = llm_param.LLMConfigParameter(protocol=llm_param.LLMClientProtocol.GOOGLE)

    _ = GoogleClient(config)

    http_options = captured["client_kwargs"]["http_options"]
    assert http_options.timeout == int(LLM_HTTP_TIMEOUT_TOTAL * 1000)
    assert http_options.headers == {"user-agent": "klaude-code/2"}


def test_google_client_sets_timeout_when_custom_base_url(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["client_kwargs"] = kwargs

    monkeypatch.setattr("klaude_code.llm.google.client.Client", _FakeClient)

    config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.GOOGLE,
        base_url="https://gemini.example.com",
    )

    _ = GoogleClient(config)

    http_options = captured["client_kwargs"]["http_options"]
    assert http_options.base_url == "https://gemini.example.com"
    assert http_options.api_version == ""
    assert http_options.timeout == int(LLM_HTTP_TIMEOUT_TOTAL * 1000)
    assert http_options.headers == {"user-agent": "klaude-code/2"}


def test_parse_google_stream_ignores_unknown_finish_reason_warning() -> None:
    class _FakeChunk:
        def __init__(self) -> None:
            self.response_id = "resp_123"
            self.model_version = None
            self.usage_metadata = None
            self.candidates = [
                SimpleNamespace(
                    finish_reason=SimpleNamespace(name="MALFORMED_RESPONSE"),
                    content=None,
                )
            ]

        def model_dump(self, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {"candidates": [{"finish_reason": "MALFORMED_RESPONSE"}]}

    class _WarningStream:
        def __init__(self) -> None:
            self._sent = False

        def __aiter__(self) -> _WarningStream:
            return self

        async def __anext__(self) -> Any:
            if self._sent:
                raise StopAsyncIteration
            self._sent = True
            warnings.warn("MALFORMED_RESPONSE is not a valid FinishReason", UserWarning, stacklevel=1)
            return _FakeChunk()

    param = llm_param.LLMCallParameter(
        input=[message.UserMessage(parts=[message.TextPart(text="hello")])],
        session_id=None,
    )
    metadata_tracker = MetadataTracker()
    state = GoogleStreamStateManager(param_model="gemini-2.5-flash")

    async def _collect_items() -> list[message.LLMStreamItem]:
        return [
            item
            async for item in parse_google_stream(
                _WarningStream(),
                param=param,
                metadata_tracker=metadata_tracker,
                state=state,
            )
        ]

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        items = asyncio.run(_collect_items())

    assert not [w for w in caught if "not a valid FinishReason" in str(w.message)]
    error, final = items
    assert isinstance(error, message.StreamErrorItem)
    assert "MALFORMED_RESPONSE" in error.error and error.retryable is False
    assert isinstance(final, message.AssistantMessage)
    assert final.stop_reason == "error"


def test_google_uses_the_gemini_4_read_timeout_for_stream_progress(monkeypatch: pytest.MonkeyPatch) -> None:
    deadlines: list[float] = []
    original_timeout_at = asyncio.timeout_at

    def record_deadline(deadline: float | None) -> asyncio.Timeout:
        assert deadline is not None
        deadlines.append(deadline - asyncio.get_running_loop().time())
        return original_timeout_at(deadline)

    async def frames():
        yield GenerateContentResponse.model_validate({"candidates": [{"finish_reason": "STOP"}]})

    async def generate_content_stream(**kwargs: Any):
        assert kwargs["config"].http_options.timeout == 1_200_000
        return frames()

    monkeypatch.setattr(
        "klaude_code.llm.google.client.Client",
        lambda **_: SimpleNamespace(
            aio=SimpleNamespace(models=SimpleNamespace(generate_content_stream=generate_content_stream)),
        ),
    )
    monkeypatch.setattr(asyncio, "timeout_at", record_deadline)

    async def run() -> None:
        client = GoogleClient(
            llm_param.LLMConfigParameter(
                protocol=llm_param.LLMClientProtocol.GOOGLE,
                model_id="gemini-4-neon",
            )
        )
        stream = await client.call(llm_param.LLMCallParameter(input=[]))
        assert [item.stop_reason async for item in stream if isinstance(item, message.AssistantMessage)] == ["stop"]

    asyncio.run(run())
    assert deadlines and all(1_199 < deadline <= 1_200 for deadline in deadlines)
