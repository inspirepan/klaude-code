import asyncio
import json

import httpx
import pytest

from klaude_code.llm.google.client import GoogleClient
from klaude_code.llm.openrouter.client import build_payload
from klaude_code.llm.openrouter.input import convert_history_to_input
from klaude_code.protocol import llm_param, message


@pytest.mark.parametrize(
    ("model_id", "thinking", "level"),
    [
        ("gemini-4-argon", None, "MEDIUM"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="low"), "LOW"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="medium"), "MEDIUM"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="high"), "HIGH"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="minimal", budget_tokens=1024), "LOW"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="none", budget_tokens=0), "LOW"),
        ("gemini-4-argon", llm_param.Thinking(type="disabled"), "LOW"),
        ("gemini-4-argon", llm_param.Thinking(budget_tokens=1024), "MEDIUM"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="xhigh"), "HIGH"),
        ("gemini-4-argon", llm_param.Thinking(reasoning_effort="max"), "HIGH"),
        ("gemini-4-carbon", llm_param.Thinking(reasoning_effort="xhigh"), "HIGH"),
        ("gemini-4-neon", llm_param.Thinking(reasoning_effort="xhigh"), "XHIGH"),
        ("gemini-4-hydrogen", llm_param.Thinking(reasoning_effort="xhigh"), "XHIGH"),
    ],
)
def test_gemini4_google_wire_payload(
    monkeypatch: pytest.MonkeyPatch, model_id: str, thinking: llm_param.Thinking | None, level: str
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content='data: {"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},'
            '"finishReason":"STOP"}]}\n\n',
        )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            monkeypatch.setattr("klaude_code.llm.google.client.create_async_http_client", lambda: http_client)
            config = llm_param.LLMConfigParameter(
                protocol=llm_param.LLMClientProtocol.GOOGLE,
                model_id=model_id,
                api_key="test-key",
                max_tokens=65536,
                temperature=0.2,
                thinking=thinking,
            )
            client = GoogleClient(config)
            stream = await client.call(
                llm_param.LLMCallParameter(
                    input=[message.UserMessage(parts=[message.TextPart(text="hi")])],
                    session_id="test-session",
                )
            )
            items = [item async for item in stream]
            assert isinstance(items[-1], message.AssistantMessage)
            assert items[-1].stop_reason == "stop"
            await client.client.aio.aclose()

    asyncio.run(run())
    assert len(requests) == 1
    request = requests[0]
    assert request.url.path.startswith("/v1beta/")
    assert request.url.path.endswith(f"{model_id}:streamGenerateContent")
    body = json.loads(request.content)
    assert body["generationConfig"] == {
        "maxOutputTokens": 65536,
        "thinkingConfig": {"include_thoughts": True, "thinking_level": level},
    }
    assert "cachedContent" not in body
    assert request.headers["x-session-id"] == "test-session"
    assert request.extensions["timeout"]["read"] == 1200.0


@pytest.mark.parametrize("with_tool", [False, True])
def test_google_replays_signature_from_empty_text_frame(monkeypatch: pytest.MonkeyPatch, with_tool: bool) -> None:
    requests: list[httpx.Request] = []
    signed_part = {"text": "", "thoughtSignature": "dGhvdWdodA=="}
    first_part = (
        {"functionCall": {"id": "call-1", "name": "check"}, "thoughtSignature": "dG9vbA=="}
        if with_tool
        else {"text": "first reply"}
    )

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        frames = (
            [([first_part], False), ([signed_part], True)]
            if len(requests) == 1
            else [([{"text": "second reply"}], True)]
        )
        events: list[str] = []
        for parts, done in frames:
            candidate: dict[str, object] = {"content": {"role": "model", "parts": parts}}
            if done:
                candidate["finishReason"] = "STOP"
            events.append(f"data: {json.dumps({'candidates': [candidate]})}\n\n")
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content="".join(events))

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            monkeypatch.setattr("klaude_code.llm.google.client.create_async_http_client", lambda: http_client)
            client = GoogleClient(
                llm_param.LLMConfigParameter(
                    protocol=llm_param.LLMClientProtocol.GOOGLE,
                    model_id="gemini-4-hydrogen",
                    api_key="test-key",
                )
            )
            first_user = message.UserMessage(parts=[message.TextPart(text="first question")])
            first_stream = await client.call(llm_param.LLMCallParameter(input=[first_user]))
            items = [item async for item in first_stream]
            reply = items[-1]
            assert isinstance(reply, message.AssistantMessage)
            assert [item.content for item in items if isinstance(item, message.AssistantTextDelta)] == (
                [] if with_tool else ["first reply"]
            )
            saved_reply = message.AssistantMessage.model_validate_json(reply.model_dump_json())
            if with_tool:
                follow_up: message.Message = message.ToolResultMessage(
                    call_id="call-1", tool_name="check", output_text="ok", status="success"
                )
            else:
                assert convert_history_to_input([saved_reply], model_name="gemini-4-hydrogen") == [
                    {"role": "assistant", "content": "first reply"}
                ]
                follow_up = message.UserMessage(parts=[message.TextPart(text="second question")])
            second_stream = await client.call(llm_param.LLMCallParameter(input=[first_user, saved_reply, follow_up]))
            async for _ in second_stream:
                pass
            await client.client.aio.aclose()

    asyncio.run(run())

    assert len(requests) == 2
    assert json.loads(requests[1].content)["contents"][1] == {
        "role": "model",
        "parts": [
            {"functionCall": {"name": "check", "args": {}}, "thoughtSignature": "dG9vbA=="}
            if with_tool
            else {"text": "first reply"},
            signed_part,
        ],
    }


@pytest.mark.parametrize(
    ("thinking", "effort"),
    [
        (None, "medium"),
        (llm_param.Thinking(reasoning_effort="low"), "low"),
        (llm_param.Thinking(reasoning_effort="medium"), "medium"),
        (llm_param.Thinking(reasoning_effort="high"), "high"),
        (llm_param.Thinking(reasoning_effort="minimal", budget_tokens=1024), "low"),
        (llm_param.Thinking(reasoning_effort="none"), "low"),
        (llm_param.Thinking(type="disabled"), "low"),
        (llm_param.Thinking(budget_tokens=1024), "medium"),
    ],
)
def test_argon_openrouter_payload(thinking: llm_param.Thinking | None, effort: str) -> None:
    payload, extra_body, _ = build_payload(
        llm_param.LLMCallParameter(
            model_id="google/gemini-4-argon",
            input=[message.UserMessage(parts=[message.TextPart(text="hi")])],
            thinking=thinking,
            temperature=0.2,
            max_tokens=65536,
        )
    )
    assert payload["model"] == "google/gemini-4-argon"
    assert payload["max_tokens"] == 65536
    assert extra_body["reasoning"] == {"effort": effort}
    assert not {"temperature", "top_p", "top_k"}.intersection(payload)
    assert not {"temperature", "top_p", "top_k"}.intersection(extra_body)


@pytest.mark.parametrize(
    ("model_id", "effort"),
    [
        ("gemini-4-argon", "high"),
        ("gemini-4-carbon", "high"),
        ("gemini-4-neon", "xhigh"),
        ("gemini-4-hydrogen", "xhigh"),
    ],
)
def test_gemini4_openrouter_xhigh_respects_model_capability(model_id: str, effort: str) -> None:
    payload, extra_body, _ = build_payload(
        llm_param.LLMCallParameter(
            model_id=f"google/{model_id}",
            input=[message.UserMessage(parts=[message.TextPart(text="hi")])],
            thinking=llm_param.Thinking(reasoning_effort="xhigh"),
        )
    )
    assert payload["model"] == f"google/{model_id}"
    assert extra_body["reasoning"] == {"effort": effort}
