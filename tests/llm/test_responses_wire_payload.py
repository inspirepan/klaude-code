import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from klaude_code.llm.chatgpt import client as chatgpt
from klaude_code.llm.input_common import apply_config_defaults
from klaude_code.llm.openai_responses import client as responses
from klaude_code.protocol import llm_param, message


@pytest.mark.parametrize("route", ["standard", "volces", "chatgpt"])
def test_responses_wire_body_matches_sdk_normalization(route: str, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=(
                'data: {"type":"response.output_text.delta","delta":"OK","output_index":0}\n\n'
                'data: {"type":"response.completed","response":{"id":"test","status":"completed",'
                '"output":[],"usage":null,"incomplete_details":null}}\n\ndata: [DONE]\n\n'
            ),
        )

    config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.CHATGPT_OAUTH
        if route == "chatgpt"
        else llm_param.LLMClientProtocol.RESPONSES,
        api_key="test-token",
        model_id="gpt-5.4",
        base_url="https://ark.cn-beijing.volces.com/api/v3" if route == "volces" else None,
    )
    param = llm_param.LLMCallParameter(
        system="system",
        session_id="run",
        prompt_cache_key="affinity",
        cache_retention="long",
        input=[
            message.UserMessage(parts=[message.TextPart(text="你好")]),
            message.AssistantMessage(
                parts=[message.ToolCallPart(id="fc_1", call_id="call_1", tool_name="Lookup", arguments_json='{"n":1}')]
            ),
            message.ToolResultMessage(
                call_id="call_1",
                tool_name="Lookup",
                status="success",
                output_text="result",
                parts=[message.ImageURLPart(url="https://example.com/image.png")],
            ),
        ],
        tools=[
            llm_param.ToolSchema(
                name="Lookup",
                type="function",
                description="Look up a number",
                parameters={"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]},
            ),
        ],
    )

    async def run() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http_client:
            reference_param = apply_config_defaults(param.model_copy(), config)
            client: responses.ResponsesClient | chatgpt.ChatGPTClient
            if route == "chatgpt":
                state = SimpleNamespace(access_token="test-token", is_expired=lambda: False)
                manager = SimpleNamespace(is_logged_in=lambda: True, get_state=lambda: state)
                monkeypatch.setattr(chatgpt, "ChatGPTTokenManager", lambda: manager)
                monkeypatch.setattr(chatgpt, "create_async_http_client", lambda: http_client)
                client = chatgpt.ChatGPTClient(config)
                reference = chatgpt.build_payload(reference_param)
            else:
                monkeypatch.setattr(responses, "create_async_http_client", lambda: http_client)
                client = responses.ResponsesClient(config)
                reference = responses.build_payload(reference_param, is_volces_base_url=route == "volces")
            raw_stream = await client.client.responses.create(**reference, stream=True)
            await raw_stream.close()
            stream = await client.call(param)
            items = [item async for item in stream]
            assert [item.content for item in items if isinstance(item, message.AssistantTextDelta)] == ["OK"]
            assert [item.stop_reason for item in items if isinstance(item, message.AssistantMessage)] == ["stop"]
            assert not any(isinstance(item, message.StreamErrorItem) for item in items)

    asyncio.run(run())
    reference_request, actual_request = requests
    body = json.loads(actual_request.content)
    assert body == json.loads(reference_request.content)
    assert actual_request.headers["authorization"] == "Bearer test-token"
    assert body["tools"][0]["parameters"]["required"] == ["n"]
    tool_output = next(item for item in body["input"] if item["type"] == "function_call_output")
    if route == "volces":
        assert tool_output["output"] == "result"
        assert tool_output["status"] == "completed"
        assert "prompt_cache_key" not in body
    else:
        assert tool_output["output"][-1]["type"] == "input_image"
        assert body["prompt_cache_key"] == "affinity"
    if route == "chatgpt":
        assert actual_request.headers["session_id"] == actual_request.headers["x-client-request-id"] == "affinity"
        assert "prompt_cache_retention" not in body
    elif route == "standard":
        assert actual_request.headers["x-session-id"] == "run"
        assert body["prompt_cache_retention"] == "24h"
