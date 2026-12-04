import asyncio
from base64 import b64decode, b64encode
from io import BytesIO
from pathlib import Path
from typing import Any, cast

import pytest
from anthropic.types.beta.beta_raw_content_block_start_event import BetaRawContentBlockStartEvent
from anthropic.types.beta.beta_raw_content_block_stop_event import BetaRawContentBlockStopEvent
from anthropic.types.beta.beta_raw_message_delta_event import BetaRawMessageDeltaEvent
from anthropic.types.beta.beta_raw_message_start_event import BetaRawMessageStartEvent
from anthropic.types.beta.beta_raw_message_stop_event import BetaRawMessageStopEvent
from PIL import Image

from klaude_code.const import (
    ANTHROPIC_BETA_CONTEXT_MANAGEMENT,
    ANTHROPIC_BETA_INTERLEAVED_THINKING,
    DEFAULT_TEMPERATURE,
)
from klaude_code.llm import image as image_module
from klaude_code.llm.anthropic import input as anthropic_input
from klaude_code.llm.anthropic.client import (
    AnthropicClient,
    AnthropicStreamStateManager,
    build_payload,
    parse_anthropic_stream,
    supports_thinking_display_updates,
)
from klaude_code.llm.input_common import request_json_size_bytes
from klaude_code.llm.usage import MetadataTracker
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.system_prompt import SYSTEM_PROMPT_DYNAMIC_BOUNDARY


def _dummy_history() -> list[message.Message]:
    return [message.UserMessage(parts=[message.TextPart(text="hi")])]


def _inline_image(width: int = 1) -> message.ImageURLPart:
    buf = BytesIO()
    with Image.new("RGB", (width, 1)) as image:
        image.save(buf, format="PNG")
    return message.ImageURLPart(url=f"data:image/png;base64,{b64encode(buf.getvalue()).decode()}", frozen=True)


def _wire_messages(payload: object) -> list[dict[str, Any]]:
    return cast(dict[str, Any], payload)["messages"]


def _wire_size(payload: object) -> int:
    options = cast(dict[str, Any], payload)
    body = {key: value for key, value in options.items() if key not in {"betas", "extra_body"}}
    return request_json_size_bytes({**body, **options.get("extra_body", {})})


def test_anthropic_payload_reuses_prepared_images(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = [tmp_path / f"{index}.png" for index in range(8)]
    payloads: list[str] = []
    for index, path in enumerate(paths):
        _, data = _inline_image(width=index + 1).url.split(",", 1)
        path.write_bytes(b64decode(data))
        payloads.append(data)

    read_paths: list[Path] = []
    original_read = Path.read_bytes

    def read_bytes(path: Path) -> bytes:
        read_paths.append(path)
        return original_read(path)

    def unexpected_decode(*_args: object, **_kwargs: object) -> bytes:
        pytest.fail("File-backed request images should never need base64 decoding")

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(image_module, "b64decode", unexpected_decode)
    images = [message.ImageFilePart(file_path=str(path), frozen=True) for path in paths]
    payload = build_payload(
        llm_param.LLMCallParameter(
            model_id="claude-sonnet-4-6",
            input=[
                message.UserMessage(parts=[*images[:4]]),
                message.ToolResultMessage(status="success", output_text="images", parts=[*images[4:]]),
            ],
        )
    )
    assert sorted(read_paths) == paths
    user, tool = _wire_messages(payload)
    blocks = user["content"] + tool["content"][0]["content"][1:]
    assert [block["source"]["data"] for block in blocks] == payloads
    assert all(block["source"]["media_type"] == "image/png" for block in blocks)


@pytest.mark.parametrize("split", [False, True])
def test_system_blocks_are_emitted_once_with_ordered_cache_controls(split: bool) -> None:
    system = f"static\n{SYSTEM_PROMPT_DYNAMIC_BOUNDARY}\ndynamic" if split else "static"
    payload = build_payload(
        llm_param.LLMCallParameter(
            model_id="claude-sonnet-4-6",
            system=system,
            input=[*_dummy_history(), message.SystemMessage(parts=[message.TextPart(text="history")])],
            cache_retention="long",
        )
    )

    blocks = list(cast(Any, payload["system"]))
    assert [block["text"] for block in blocks[1:]] == (
        ["static", "dynamic", "history"] if split else ["static", "history"]
    )
    assert ["cache_control" in block for block in blocks] == (
        [True, True, True, False] if split else [True, True, False]
    )
    markers = [
        block["cache_control"]
        for block in [*blocks, *_wire_messages(payload)[0]["content"]]
        if "cache_control" in block
    ]
    assert markers == [{"type": "ephemeral", "ttl": "1h"}] * (4 if split else 3)


def test_conversation_breakpoint_looks_back_to_image_before_empty_text_and_thinking() -> None:
    payload = build_payload(
        llm_param.LLMCallParameter(
            model_id="claude-sonnet-4-6",
            input=[
                message.UserMessage(parts=[_inline_image(), message.TextPart(text="")]),
                message.AssistantMessage(
                    parts=[
                        message.ThinkingTextPart(text="thinking"),
                        message.ThinkingSignaturePart(signature="signature"),
                    ]
                ),
            ],
        )
    )
    user, assistant = _wire_messages(payload)
    assert user["content"][0]["type"] == "image"
    assert user["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in user["content"][1]
    assert assistant["content"][0]["type"] == "thinking"
    assert "cache_control" not in assistant["content"][0]


def test_anthropic_only_resizes_large_image_after_twenty_sent_images() -> None:
    first_image = _inline_image(width=2500)
    old_turn = message.UserMessage(parts=[first_image])
    new_turn = message.UserMessage(parts=[message.ImageURLPart(url="https://example.com/new.png")] * 19)
    tool_result = message.ToolResultMessage(
        call_id="call_image", status="success", output_text="image", parts=[_inline_image()]
    )
    missing_image = message.UserMessage(parts=[message.ImageURLPart(url="data:image/png;base64,invalid")])

    def first_image_bytes(history: list[message.Message]) -> bytes:
        payload = build_payload(llm_param.LLMCallParameter(input=history, model_id="claude-sonnet-4-6"))
        return b64decode(_wire_messages(payload)[0]["content"][0]["source"]["data"])

    assert first_image_bytes([old_turn]) == first_image_bytes([old_turn, new_turn, missing_image])
    with Image.open(BytesIO(first_image_bytes([old_turn, new_turn, tool_result]))) as resized:
        assert resized.width == 2000


def test_anthropic_image_count_limit_replaces_oldest_images_inside_tool_results() -> None:
    tool_result = message.ToolResultMessage(
        call_id="call_image", status="success", output_text="image", parts=[_inline_image()]
    )
    recent = message.UserMessage(
        parts=[message.ImageURLPart(url=f"https://example.com/{index}.png") for index in range(101)]
    )
    payload = build_payload(llm_param.LLMCallParameter(input=[tool_result, recent], model_id="claude-sonnet-4-6"))

    tool_msg, user_msg = _wire_messages(payload)
    assert tool_msg["content"][0]["content"][-1]["type"] == "text"
    assert user_msg["content"][0]["type"] == "text"
    kept = user_msg["content"][1:]
    assert [block["source"]["url"] for block in kept] == [f"https://example.com/{index}.png" for index in range(1, 101)]
    assert kept[-1]["cache_control"] == {"type": "ephemeral"}


def test_anthropic_request_budget_uses_whole_utf8_body_and_evicts_oldest_inline_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_image_msg = message.UserMessage(parts=[_inline_image()])
    last_image_msg = message.UserMessage(
        parts=[_inline_image(), message.ImageURLPart(url="https://example.com/image.png")]
    )
    param = llm_param.LLMCallParameter(
        input=[first_image_msg, last_image_msg],
        system="大" * 512,
        tools=_dummy_tools(),
        model_id="claude-sonnet-4-6",
    )
    original_payload = build_payload(param)
    original_messages = _wire_messages(original_payload)
    original_size = _wire_size(original_payload)
    monkeypatch.setattr(anthropic_input, "_REQUEST_BYTE_LIMIT", original_size - 1)
    monkeypatch.setattr(anthropic_input, "_REQUEST_TRIM_TARGET_BYTES", original_size - 70)

    new_messages = _wire_messages(build_payload(param))
    assert new_messages[0]["content"][0]["text"] == "[image omitted from request: request size limit]"
    assert new_messages[1] == original_messages[1]


def test_anthropic_request_budget_preserves_cache_marker_when_removing_marked_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    param = llm_param.LLMCallParameter(
        input=[message.UserMessage(parts=[_inline_image()])],
        model_id="claude-sonnet-4-6",
        cache_retention="long",
    )
    size = _wire_size(build_payload(param))
    monkeypatch.setattr(anthropic_input, "_REQUEST_BYTE_LIMIT", size - 1)
    monkeypatch.setattr(anthropic_input, "_REQUEST_TRIM_TARGET_BYTES", size - 70)

    assert _wire_messages(build_payload(param))[0]["content"] == [
        {
            "type": "text",
            "text": "[image omitted from request: request size limit]",
            "cache_control": {"type": "ephemeral", "ttl": "1h"},
        }
    ]


def test_anthropic_byte_eviction_preserves_full_size_variants_when_twenty_images_remain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_remote = message.ImageURLPart(url="https://example.com/old.png")
    wide = _inline_image(width=2500)
    user = message.UserMessage(
        parts=[old_remote, _inline_image(), wide, *[message.ImageURLPart(url="https://example.com/new.png")] * 18]
    )
    param = llm_param.LLMCallParameter(input=[user], model_id="claude-sonnet-4-6")
    initial_size = _wire_size(build_payload(param))
    monkeypatch.setattr(anthropic_input, "_REQUEST_BYTE_LIMIT", initial_size - 1)
    monkeypatch.setattr(anthropic_input, "_REQUEST_TRIM_TARGET_BYTES", initial_size - 32)

    payload = build_payload(param)
    blocks = _wire_messages(payload)[0]["content"]
    assert _wire_size(payload) < initial_size
    assert blocks[0]["source"]["url"] == old_remote.url
    assert blocks[1]["type"] == "text"
    assert blocks[2]["source"]["data"] == wide.url.split(",", 1)[1]
    assert sum(block["type"] == "image" for block in blocks) == 20


def test_anthropic_non_image_payload_over_limit_fails_before_sdk_call(monkeypatch: pytest.MonkeyPatch) -> None:
    client = AnthropicClient(
        llm_param.LLMConfigParameter(
            protocol=llm_param.LLMClientProtocol.ANTHROPIC, model_id="claude-sonnet-4-6", api_key="test"
        )
    )

    def _unexpected_create(**kwargs: object) -> None:
        pytest.fail(f"Unexpected API request with {list(kwargs)}")

    monkeypatch.setattr(client.client.beta.messages, "create", _unexpected_create)
    param = llm_param.LLMCallParameter(input=_dummy_history(), system="大" * 7_000_000)

    async def _run() -> list[message.LLMStreamItem]:
        try:
            stream = await client.call(param)
            return [item async for item in stream]
        finally:
            await client.client.close()

    items = asyncio.run(_run())
    assert isinstance(items[0], message.StreamErrorItem)
    assert "20,000,000 bytes" in items[0].error
    assert "compact the conversation" in items[0].error


def _dummy_tools() -> list[llm_param.ToolSchema]:
    return [
        llm_param.ToolSchema(
            name="write",
            type="function",
            description="Write a file",
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["file_path", "content"],
                "additionalProperties": False,
            },
        )
    ]


class _FakeAnthropicStream:
    def __init__(self, events: list[object]) -> None:
        self._events = events

    def __await__(self):
        async def _return_self() -> "_FakeAnthropicStream":
            return self

        return _return_self().__await__()

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        for event in self._events:
            yield event
        yield BetaRawMessageStopEvent(type="message_stop")


def test_build_payload_omits_interleaved_beta_for_adaptive_sonnet_46() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-4-6",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    # Adaptive thinking has interleaved-thinking built in; no beta header needed
    assert ANTHROPIC_BETA_INTERLEAVED_THINKING not in payload.get("betas", [])


def test_build_payload_omits_interleaved_beta_for_adaptive_sonnet_5_5() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-5-5",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    assert ANTHROPIC_BETA_INTERLEAVED_THINKING not in payload.get("betas", [])


@pytest.mark.parametrize("effort", ["low", "medium", "high", "xhigh", "max"])
def test_build_payload_uses_adaptive_thinking_without_sampling_for_haiku_55(effort: str) -> None:
    param = llm_param.LLMCallParameter.model_validate(
        {
            "input": _dummy_history(),
            "model_id": "claude-haiku-5-5",
            "thinking": {"type": "adaptive"},
            "effort": effort,
            "temperature": 0.2,
            "max_tokens": 128000,
            "tools": _dummy_tools(),
        }
    )

    payload = build_payload(param)

    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert payload["output_config"] == {"effort": effort}
    assert payload["max_tokens"] == 128000
    assert ANTHROPIC_BETA_INTERLEAVED_THINKING not in payload.get("betas", [])
    assert payload.get("context_management") == {"edits": [{"type": "clear_thinking_20251015", "keep": "all"}]}
    assert not {"temperature", "top_p", "top_k"}.intersection(payload)
    assert not {"temperature", "top_p", "top_k"}.intersection(payload.get("extra_body", {}))
    tools = list(payload["tools"])
    assert cast(dict[str, Any], tools[0])["eager_input_streaming"] is True


def test_build_payload_adds_context_management_beta_when_thinking_enabled() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-opus-4-7",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    assert ANTHROPIC_BETA_CONTEXT_MANAGEMENT in payload.get("betas", [])
    assert payload.get("context_management") == {
        "edits": [{"type": "clear_thinking_20251015", "keep": "all"}],
    }


def test_build_payload_skips_context_management_without_thinking() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-4-6",
    )

    payload = build_payload(param)

    assert "context_management" not in payload
    assert ANTHROPIC_BETA_CONTEXT_MANAGEMENT not in payload.get("betas", [])


@pytest.mark.parametrize(
    "model_id",
    ["claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"],
)
def test_build_payload_omits_temperature_for_models_that_reject_sampling(model_id: str) -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id=model_id,
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    assert "temperature" not in payload.get("extra_body", {})


def test_build_payload_includes_temperature_for_opus_46() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-opus-4-6",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    # The SDK typings no longer carry temperature, so it travels as an extra
    # body key that `create()` merges into the request body.
    assert cast(dict[str, Any], payload)["extra_body"] == {"temperature": DEFAULT_TEMPERATURE}


@pytest.mark.parametrize(
    "model_id",
    [
        "claude-opus-4-6",
        "claude-opus-4-7",
        "claude-opus-4-8",
        "claude-opus-5",
        "claude-sonnet-4-6",
        "claude-sonnet-5-5",
        "claude-fable-5",
    ],
)
def test_build_payload_sets_thinking_display_summarized_for_adaptive_models(model_id: str) -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id=model_id,
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    thinking = payload.get("thinking")
    assert thinking is not None
    assert thinking["type"] == "adaptive"  # type: ignore[index]
    assert thinking["display"] == "summarized"  # type: ignore[index]


def test_build_payload_requests_progress_updates_for_opus_55() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-opus-5-5",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param, allow_thinking_display_updates=True)

    assert payload["thinking"] == {"type": "adaptive", "display": "updates"}
    assert "thinking-display-updates-2026-08-18" in payload["betas"]


def test_build_payload_falls_back_to_summarized_for_opus_55_behind_proxy() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-opus-5-5",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert "thinking-display-updates-2026-08-18" not in payload.get("betas", [])


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (None, True),
        ("https://api.anthropic.com", True),
        ("https://api.youtu.uk/anthropic", False),
    ],
)
def test_supports_thinking_display_updates(base_url: str | None, expected: bool) -> None:
    assert supports_thinking_display_updates(base_url) is expected


def test_build_payload_omits_thinking_display_for_unknown_adaptive_model() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="custom-adaptive-model",
        thinking=llm_param.Thinking(type="adaptive"),
    )

    payload = build_payload(param)

    thinking = payload.get("thinking")
    assert thinking is not None
    assert "display" not in thinking  # type: ignore[operator]


def test_build_payload_includes_interleaved_beta_when_needed() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-3-7-sonnet-20250219",
        thinking=llm_param.Thinking(type="enabled", budget_tokens=1024),
    )

    payload = build_payload(param)

    assert ANTHROPIC_BETA_INTERLEAVED_THINKING in payload.get("betas", [])


def test_build_payload_sets_explicit_disabled_thinking() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-4-6",
        thinking=llm_param.Thinking(type="disabled"),
    )

    payload = build_payload(param)

    assert payload.get("thinking") == {"type": "disabled"}
    assert "context_management" not in payload


def test_build_payload_enables_eager_input_streaming_for_claude_tools() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-4-6",
        tools=_dummy_tools(),
    )

    payload = build_payload(param)

    tools = list(payload.get("tools", []))
    assert "type" not in tools[0]
    assert tools[0]["eager_input_streaming"] is True  # type: ignore[typeddict-item]


@pytest.mark.parametrize("model_id", ["claude-opus-4-7", "claude-opus-4-8", "claude-opus-5", "claude-opus-5-5"])
def test_build_payload_enables_eager_input_streaming_for_new_opus_models(model_id: str) -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id=model_id,
        tools=_dummy_tools(),
    )

    payload = build_payload(param)

    tools = list(payload.get("tools", []))
    assert tools[0]["eager_input_streaming"] is True  # type: ignore[typeddict-item]


def test_build_payload_enables_eager_input_streaming_for_sonnet_5_5() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-5-5",
        tools=_dummy_tools(),
    )

    payload = build_payload(param)

    tools = list(payload.get("tools", []))
    assert tools[0]["eager_input_streaming"] is True  # type: ignore[typeddict-item]


def test_build_payload_does_not_enable_eager_input_streaming_for_non_claude_models() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="deepseek-v4-flash",
        tools=_dummy_tools(),
    )

    payload = build_payload(param)

    tools = list(payload.get("tools", []))
    assert "eager_input_streaming" not in tools[0]


def test_build_payload_preserves_empty_deepseek_thinking_before_tool_use() -> None:
    param = llm_param.LLMCallParameter(
        input=[
            message.UserMessage(parts=[message.TextPart(text="call tool")]),
            message.AssistantMessage(
                parts=[
                    message.ThinkingTextPart(text="", model_id="deepseek-v4-pro"),
                    message.ToolCallPart(call_id="toolu_test", tool_name="write", arguments_json='{"file_path":"x"}'),
                ]
            ),
            message.ToolResultMessage(
                call_id="toolu_test",
                tool_name="write",
                status="success",
                output_text="ok",
            ),
        ],
        model_id="deepseek-v4-pro",
        thinking=llm_param.Thinking(type="enabled", budget_tokens=1024),
    )

    payload = build_payload(param)

    payload_messages = list(payload["messages"])
    assistant_content = payload_messages[1]["content"]
    assert not isinstance(assistant_content, str)
    blocks = [cast(dict[str, Any], block) for block in assistant_content]
    assert blocks[0] == {"type": "thinking", "thinking": ""}
    assert blocks[1]["type"] == "tool_use"


def test_build_payload_adds_empty_deepseek_thinking_for_legacy_tool_use_without_thinking() -> None:
    param = llm_param.LLMCallParameter(
        input=[
            message.UserMessage(parts=[message.TextPart(text="call tool")]),
            message.AssistantMessage(
                parts=[
                    message.ToolCallPart(call_id="toolu_test", tool_name="write", arguments_json='{"file_path":"x"}')
                ],
                stop_reason="tool_use",
            ),
            message.ToolResultMessage(
                call_id="toolu_test",
                tool_name="write",
                status="success",
                output_text="ok",
            ),
        ],
        model_id="deepseek-v4-pro",
        thinking=llm_param.Thinking(type="enabled", budget_tokens=1024),
    )

    payload = build_payload(param)

    payload_messages = list(payload["messages"])
    assistant_content = payload_messages[1]["content"]
    assert not isinstance(assistant_content, str)
    blocks = [cast(dict[str, Any], block) for block in assistant_content]
    assert blocks[0] == {"type": "thinking", "thinking": ""}
    assert blocks[1]["type"] == "tool_use"


def test_build_payload_adds_empty_deepseek_thinking_for_cross_model_tool_use() -> None:
    param = llm_param.LLMCallParameter(
        input=[
            message.UserMessage(parts=[message.TextPart(text="call tool")]),
            message.AssistantMessage(
                parts=[
                    message.ThinkingTextPart(text="gpt thought", model_id="gpt-5.5"),
                    message.ThinkingSignaturePart(signature="gpt-sig", model_id="gpt-5.5", format="openai"),
                    message.ToolCallPart(call_id="toolu_test", tool_name="write", arguments_json='{"file_path":"x"}'),
                ],
                stop_reason="stop",
            ),
            message.ToolResultMessage(
                call_id="toolu_test",
                tool_name="write",
                status="success",
                output_text="ok",
            ),
        ],
        model_id="deepseek-v4-pro",
        thinking=llm_param.Thinking(type="enabled", budget_tokens=1024),
    )

    payload = build_payload(param)

    payload_messages = list(payload["messages"])
    assistant_content = payload_messages[1]["content"]
    assert not isinstance(assistant_content, str)
    blocks = [cast(dict[str, Any], block) for block in assistant_content]
    assert blocks[0]["type"] == "text"
    assert "gpt thought" in blocks[0]["text"]
    assert blocks[1] == {"type": "thinking", "thinking": ""}
    assert blocks[2]["type"] == "tool_use"


@pytest.mark.parametrize(
    ("delta_usage", "expected_input", "expected_writes", "expected_1h_writes"),
    [
        ({}, 18, 6, 4),
        ({"cache_creation_input_tokens": 3}, 15, 3, 3),
        (
            {"cache_creation": {"ephemeral_1h_input_tokens": 2, "ephemeral_5m_input_tokens": 8}},
            22,
            10,
            2,
        ),
    ],
)
def test_parse_anthropic_stream_reads_stop_reason_and_cache_write_breakdown(
    delta_usage: dict[str, object], expected_input: int, expected_writes: int, expected_1h_writes: int
) -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-4-6",
        context_limit=1000,
        max_tokens=256,
    )
    stream = _FakeAnthropicStream(
        [
            BetaRawMessageStartEvent.model_validate(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 0,
                            "cache_read_input_tokens": 2,
                            "cache_creation_input_tokens": 6,
                            "cache_creation": {"ephemeral_1h_input_tokens": 4, "ephemeral_5m_input_tokens": 2},
                        },
                    },
                }
            ),
            BetaRawMessageDeltaEvent.model_validate(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 5, **delta_usage},
                }
            ),
        ]
    )

    async def _collect() -> list[message.LLMStreamItem]:
        items: list[message.LLMStreamItem] = []
        async for item in parse_anthropic_stream(
            stream,
            param,
            MetadataTracker(),
            AnthropicStreamStateManager(model_id=str(param.model_id)),
        ):
            items.append(item)
        return items

    items = asyncio.run(_collect())

    assert isinstance(items[-1], message.AssistantMessage)
    assert items[-1].stop_reason == "tool_use"
    assert items[-1].usage is not None
    assert items[-1].usage.input_tokens == expected_input
    assert items[-1].usage.cache_write_tokens == expected_writes
    assert items[-1].usage.cache_write_1h_tokens == expected_1h_writes


def test_parse_anthropic_stream_skips_malformed_start_and_custom_gateway_events() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="claude-sonnet-4-6",
        context_limit=1000,
        max_tokens=256,
    )
    # Newer SDKs construct unknown SSE frames as the first union variant, and a gateway
    # may send message_start without a message or without usage. None may crash the
    # parser or clobber state from the real message_start.
    usage_less_start = BetaRawMessageStartEvent.model_construct(
        type="message_start",
        message={
            "id": "msg_no_usage",
            "type": "message",
            "role": "assistant",
            "content": [],
            "model": "claude-sonnet-4-6",
        },
    )
    malformed_start = BetaRawMessageStartEvent.model_construct(type="message_start")
    custom_gateway_event = BetaRawMessageStartEvent.model_construct(
        type="gateway_cost",
        gateway_cost={"currency": "USD", "cost_usd": "0.00172"},
    )
    stream = _FakeAnthropicStream(
        [
            usage_less_start,
            BetaRawMessageStartEvent.model_validate(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "claude-sonnet-4-6",
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                        },
                    },
                }
            ),
            malformed_start,
            custom_gateway_event,
            BetaRawMessageDeltaEvent.model_validate(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 5},
                }
            ),
        ]
    )

    async def _collect() -> list[message.LLMStreamItem]:
        items: list[message.LLMStreamItem] = []
        async for item in parse_anthropic_stream(
            stream,
            param,
            MetadataTracker(),
            AnthropicStreamStateManager(model_id=str(param.model_id)),
        ):
            items.append(item)
        return items

    items = asyncio.run(_collect())

    assert isinstance(items[-1], message.AssistantMessage)
    assert items[-1].response_id == "msg_test"
    assert items[-1].stop_reason == "tool_use"


def test_parse_anthropic_stream_adds_deepseek_empty_thinking_for_tool_use_without_thinking() -> None:
    param = llm_param.LLMCallParameter(
        input=_dummy_history(),
        model_id="deepseek-v4-pro",
        context_limit=1000,
        max_tokens=256,
        thinking=llm_param.Thinking(type="enabled", budget_tokens=1024),
    )
    stream = _FakeAnthropicStream(
        [
            BetaRawMessageStartEvent.model_validate(
                {
                    "type": "message_start",
                    "message": {
                        "id": "msg_test",
                        "type": "message",
                        "role": "assistant",
                        "content": [],
                        "model": "deepseek-v4-pro",
                        "usage": {
                            "input_tokens": 10,
                            "output_tokens": 0,
                            "cache_read_input_tokens": 0,
                            "cache_creation_input_tokens": 0,
                        },
                    },
                }
            ),
            BetaRawContentBlockStartEvent.model_validate(
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {
                        "type": "tool_use",
                        "id": "toolu_test",
                        "name": "write",
                        "input": {},
                    },
                }
            ),
            BetaRawContentBlockStopEvent.model_validate({"type": "content_block_stop", "index": 0}),
            BetaRawMessageDeltaEvent.model_validate(
                {
                    "type": "message_delta",
                    "delta": {"stop_reason": "tool_use"},
                    "usage": {"output_tokens": 5},
                }
            ),
        ]
    )

    async def _collect() -> list[message.LLMStreamItem]:
        items: list[message.LLMStreamItem] = []
        async for item in parse_anthropic_stream(
            stream,
            param,
            MetadataTracker(),
            AnthropicStreamStateManager(model_id=str(param.model_id)),
        ):
            items.append(item)
        return items

    items = asyncio.run(_collect())

    assert isinstance(items[-1], message.AssistantMessage)
    parts = items[-1].parts
    assert isinstance(parts[0], message.ThinkingTextPart)
    assert parts[0].text == ""
    assert parts[0].model_id == "deepseek-v4-pro"
    assert isinstance(parts[1], message.ToolCallPart)
