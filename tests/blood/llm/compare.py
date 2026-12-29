"""Compare native request fixtures to the Python builders without contacting any service."""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import subprocess
import tempfile
from collections.abc import AsyncIterator, Iterator
from difflib import unified_diff
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import yaml
import zstandard
from anthropic._models import construct_type_unchecked as construct_anthropic
from anthropic.types.beta import BetaRawMessageStreamEvent
from google.genai import _common, models, types
from openai import APIStatusError, OpenAI
from openai._models import construct_type_unchecked as construct_openai
from openai.types.chat import ChatCompletionChunk
from openai.types.responses import ResponseStreamEvent

from klaude_code.llm.anthropic import client as anthropic
from klaude_code.llm.anthropic.input import request_image_hashes
from klaude_code.llm.chatgpt import client as chatgpt
from klaude_code.llm.google import client as google
from klaude_code.llm.google.input import convert_history_to_contents
from klaude_code.llm.input_common import apply_config_defaults
from klaude_code.llm.openai_compatible import client as chat
from klaude_code.llm.openai_compatible.stream import ChatReasoningParser, OpenAILLMStream
from klaude_code.llm.openai_responses import client as responses
from klaude_code.llm.openrouter import client as router
from klaude_code.llm.stream import provider_exception_item
from klaude_code.llm.usage import MetadataTracker
from klaude_code.prompts.messages import build_stream_error_continuation_prompt
from klaude_code.protocol import message
from klaude_code.protocol.llm_param import LLMCallParameter, LLMConfigParameter

ROOT = Path(__file__).resolve().parents[3]
PNG = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAAbitOmMAAAAASUVORK5CYII="
)
MODELS = [
    ("openai", "deepseek-v4"),
    ("openai", "gpt-4.1"),
    ("responses", "gpt-5"),
    ("responses", "gpt-6.3-astra"),
    ("responses", "gpt-5.3-volces"),
    ("chatgpt_oauth", "gpt-5.1-codex-mini"),
    ("chatgpt_oauth", "gpt-6-sol"),
    ("openrouter", "anthropic/claude-opus-4.7"),
    ("openrouter", "openai/gpt-5.6"),
    ("openrouter", "z-ai/glm-5"),
    ("openrouter", "x-ai/grok"),
    ("openrouter", "google/gemini-4-neon"),
    ("anthropic", "claude-opus-5-5"),
    ("anthropic", "deepseek-v4"),
    ("anthropic", "claude-sonnet-4-6"),
    ("bedrock", "us.anthropic.claude-opus-4-6-v1:0"),
    ("google", "gemini-2.5-pro"),
    ("google", "gemini-3.1-pro"),
    ("google", "gemini-4-neon"),
    ("google", "gemini-4-argon"),
]


type Json = dict[str, Any]


def catalog_fixtures() -> Iterator[Json]:
    # Read only protocol and model ids. No local configuration or auth discovery.
    catalog = yaml.safe_load((ROOT / "src/klaude_code/config/assets/builtin_config.yaml").read_text())
    models = dict.fromkeys(MODELS)
    for provider in catalog["provider_list"]:
        for entry in provider.get("model_list") or []:
            if entry.get("model_id"):
                models[(provider["protocol"], entry["model_id"])] = None
    variants: list[Json] = [
        {"max_tokens": None},
        {"max_tokens": 0},
        {},
        {"thinking": {}},
        {"thinking": {"type": "enabled"}, "temperature": 0.3, "verbosity": "high", "effort": "low"},
        {"thinking": {"type": "adaptive"}, "temperature": 0.6, "effort": "max", "fast_mode": True},
        {"thinking": {"type": "disabled", "budget_tokens": 0}, "temperature": 0, "cache_retention": "none"},
        {"thinking": {"type": "enabled", "budget_tokens": -1}, "temperature": 1, "cache_retention": "short"},
        {
            "thinking": {"reasoning_mode": "pro", "reasoning_summary": "auto", "reasoning_context": "auto"},
            "cache_retention": "long",
            "service_tier": "flex",
        },
        {
            "thinking": {"reasoning_effort": "high", "budget_tokens": 50},
            "speed": "ultra",
            "service_tier": "ultra",
            "fast_mode": True,
        },
        {
            "thinking": {"reasoning_effort": "xhigh"},
            "provider_routing": {
                "quantizations": ["fp16"],
                "only": ["example"],
                "order": [],
                "ignore": None,
                "require_parameters": False,
                "max_price": {"prompt": 0.3, "completion": 1, "image": None},
                "experimental": {},
            },
        },
        {"thinking": {"reasoning_effort": "minimal"}, "verbosity": "low", "prompt_cache_key": "", "session_id": ""},
        {"thinking": {"reasoning_effort": "max"}, "effort": "xhigh", "prompt_cache_key": "xyz"},
        {"thinking": {"reasoning_effort": "none"}, "temperature": 0.7},
        {
            "thinking": {
                "reasoning_effort": "low",
                "reasoning_context": "current_turn",
                "reasoning_mode": "standard",
                "reasoning_summary": "concise",
            },
            "effort": "medium",
        },
    ]
    messages = [{"role": "user", "parts": [{"type": "text", "text": "question"}]}]
    for protocol, model_id in models:
        base = {
            "protocol": protocol,
            "model_id": model_id,
            "aws_region": "us-west-2",
            "api_key": "dummy",
            "max_tokens": 123,
            "session_id": "session",
        }
        for variant in variants:
            yield {"model": {**base, **variant}, "system": "prompt", "messages": messages, "tools": []}
        if protocol == "anthropic":
            proxy = {**base, "base_url": "https://gateway.test/anthropic", "thinking": {"type": "adaptive"}}
            yield {"model": proxy, "system": "prompt", "messages": messages, "tools": []}


def replay_fixtures() -> Iterator[list[Json]]:
    def message_for(role: str, *parts: Json | str, **fields: Any) -> Json:
        content = [{"type": "text", "text": part} if isinstance(part, str) else part for part in parts]
        return {"role": role, "parts": content, **fields}

    def assistant(*parts: Json | str, **fields: Any) -> Json:
        return message_for("assistant", *parts, **fields)

    user = message_for("user", "question")
    image = {"type": "image_url", "url": PNG, "frozen": True, "source_file_path": "test.png"}
    hint = message_for("developer", "after", image)
    prepend = message_for("developer", "before", attachment_position="prepend")
    thought = {"type": "thinking_text", "text": "thought"}
    signature = {"type": "thinking_signature", "signature": "QUJD"}
    call = {"type": "tool_call", "tool_name": "Read", "call_id": "call", "arguments_json": "{}"}
    result = message_for("tool", tool_name="Read", call_id="call", status="success", output_text="ok")
    picture = {**result, "parts": [image]}
    yield [message_for("user", "")]
    yield [message_for("user")]
    yield [user, assistant(""), user]
    yield [user, assistant(), user]
    yield [user, assistant("first", "second")]
    yield [user, assistant("x", thought, "y", {**thought, "text": "new"}), user]
    yield [user, assistant({**thought, "text": ""}, signature), user]
    yield [user, assistant(thought, signature), user]
    yield [user, assistant(thought, {**signature, "format": "openai"}, call), result]
    yield [user, assistant({**signature, "standalone": True}, call, signature), picture]
    yield [user, assistant(call), {**picture, "output_text": ""}, hint]
    yield [user, assistant(call), hint, result, prepend]
    yield [user, assistant("a"), prepend, hint, user]
    yield [prepend, user, hint]
    yield [user, hint, hint, prepend]
    for arguments in ("{bad", "[1]", '{"p":1,"a":2}'):
        yield [user, assistant({**call, "arguments_json": arguments, "id": "fc_1"}), result]
    for raw in ("patch", ""):
        yield [user, assistant({**call, "custom_input": raw}), picture]
    yield [user, assistant({**thought, "model_id": "other"}, {**signature, "model_id": "other"}, call), result]
    yield [
        user,
        assistant({**thought, "reasoning_field": "reasoning_content"}, {**thought, "reasoning_field": "reasoning"}),
        user,
    ]
    native = {"format": "MiniMax-response-v1", "id": "rs_1"}
    yield [
        user,
        assistant({**thought, **native, "reasoning_field": "reasoning_details"}, {**signature, **native}),
        user,
    ]
    yield [
        user,
        assistant(
            {**signature, "format": "openai", "id": "rs_1"}, thought, {**signature, "format": "openai", "id": "rs_2"}
        ),
        user,
    ]
    yield [user, assistant("text", phase="final_answer", end_turn=True), user]
    yield [user, assistant(thought, call, signature), result, user]
    yield [user, assistant("a"), assistant("b"), user]
    yield [message_for("system", "legacy")]
    yield [hint]
    yield [user, assistant(call), result, assistant(call), result]
    yield [user, assistant("hello"), user, assistant("more"), message_for("user", "", image, "date")]
    yield [user, message_for("system", "late"), user]
    yield [user, assistant("there"), hint, user]
    yield [user, assistant(call), result, prepend, hint]
    yield [user, assistant("before"), hint, assistant("after")]


def fixtures() -> Iterator[dict[str, Any]]:
    yield from catalog_fixtures()
    image = {"type": "image_url", "url": PNG, "frozen": True}
    tools = [
        {
            "name": "Patch",
            "description": "Apply patch",
            "parameters": {"type": "object", "properties": {"patch": {"type": "string"}}},
            "freeform_format": {"type": "grammar", "syntax": "lark", "definition": "start: /.+/"},
        },
        {"name": "Read", "description": "Read", "parameters": {"type": "object", "properties": {}}},
    ]
    user = {"role": "user", "parts": [{"type": "text", "text": "你好"}, image]}
    hint = {"role": "developer", "parts": [{"type": "text", "text": "hint"}, image]}
    history = [
        {"role": "system", "parts": [{"type": "text", "text": "legacy"}]},
        user,
        {**hint, "attachment_position": "prepend"},
        {
            "role": "assistant",
            "phase": "commentary",
            "parts": [
                {"type": "thinking_text", "text": "idea", "reasoning_field": "reasoning_details"},
                {"type": "thinking_signature", "signature": "QUJD", "format": "google"},
                {"type": "thinking_text", "text": "older", "model_id": "other"},
                {"type": "text", "text": "opening"},
                {"type": "text", "phase": "final_answer", "text": "done"},
                {"type": "tool_call", "call_id": "a", "tool_name": "Read", "arguments_json": "{}"},
                {
                    "type": "tool_call",
                    "call_id": "b",
                    "tool_name": "Patch",
                    "arguments_json": "{}",
                    "custom_input": "abc",
                },
            ],
        },
        hint,
        {"role": "tool", "call_id": "a", "tool_name": "Read", "status": "success", "output_text": "", "parts": [image]},
        {"role": "tool", "call_id": "b", "tool_name": "Patch", "status": "error", "output_text": "bad"},
        {"role": "assistant", "parts": [{"type": "text", "text": "retry"}]},
        hint,
    ]
    for protocol, model_id in MODELS:
        model: dict[str, Any] = {
            "protocol": protocol,
            "model_id": model_id,
            "session_id": "session",
            "aws_region": "us-west-2",
            "api_key": "dummy",
            "max_tokens": 321,
        }
        if model_id.endswith("volces"):
            model["base_url"] = "https://ark.cn-beijing.volces.com/api/v3"
        yield {"model": model, "system": "", "messages": [], "tools": []}
        for replay in replay_fixtures():
            yield {"model": model, "system": "test", "messages": replay, "tools": []}
        yield {"model": model, "system": "prompt", "messages": [user], "tools": tools}
        for extra in [
            {"thinking": {"type": "adaptive"}, "effort": "high", "fast_mode": True, "cache_retention": "long"},
            {"thinking": {"type": "enabled", "budget_tokens": 256}, "temperature": 0, "supports_vision": False},
            {"thinking": {"type": "disabled"}, "service_tier": "priority", "cache_retention": "none"},
            {"thinking": {"type": "enabled", "budget_tokens": -1}, "temperature": 1, "cache_retention": "short"},
            {
                "thinking": {"reasoning_effort": "xhigh", "reasoning_mode": "pro", "reasoning_context": "all_turns"},
                "provider_routing": {"only": ["fast"]},
                "verbosity": "max",
                "prompt_cache_key": "中" * 70,
                "temperature": 0.2,
            },
        ]:
            yield {
                "model": {**model, **extra},
                "system": "static\n__SYSTEM_PROMPT_DYNAMIC_BOUNDARY__\ndynamic",
                "messages": history,
                "tools": tools,
            }


def expected(fixture: dict[str, Any]) -> dict[str, Any]:
    model = fixture["model"]
    protocol = model["protocol"]
    args = {key: value for key, value in model.items() if key in LLMCallParameter.model_fields}
    param = LLMCallParameter.model_validate(
        {**args, "system": fixture["system"], "tools": fixture["tools"], "input": fixture["messages"]}
    )
    param = apply_config_defaults(param, LLMConfigParameter.model_validate(model))
    if protocol == "google":
        data = types._GenerateContentParameters(
            model=param.model_id,
            contents=cast(Any, convert_history_to_contents(param.input, param.model_id)),
            config=google._build_config(param),
        )
        try:
            request = models._GenerateContentParameters_to_mldev(cast(Any, SimpleNamespace(vertexai=False)), data)
        except ValueError as exc:
            if str(exc) != "contents are required.":
                raise
            return {"error": str(exc), "error_kind": "invalid_request", "retryable": False}
        request.pop("_url", None)
        return _common.encode_unserializable_types(_common.convert_to_dict(request))
    if protocol in ("anthropic", "bedrock"):
        updates = protocol == "anthropic" and anthropic.supports_thinking_display_updates(model.get("base_url"))
        body = dict(anthropic.build_payload(param, allow_thinking_display_updates=updates))
        body.update(cast(dict[str, Any], body.pop("extra_body", {})))
        betas = body.pop("betas", [])
        if protocol == "bedrock":
            del body["stream"], body["model"]
            body["anthropic_version"] = "bedrock-2023-05-31"
            if betas:
                body["anthropic_beta"] = betas
        return body
    if protocol == "responses":
        return {
            **responses.build_payload(param, is_volces_base_url="volces.com" in model.get("base_url", "")),
            "stream": True,
        }
    if protocol == "chatgpt_oauth":
        return {**chatgpt.build_payload(param), "stream": True}
    base, extra, *_ = router.build_payload(param) if protocol == "openrouter" else chat.build_payload(param)
    return {**base, **extra}


def event_cases(protocol: str) -> Iterator[list[dict[str, Any]]]:
    if protocol in ("openai", "openrouter"):

        def delta(**values: Any) -> dict[str, Any]:
            return {"id": "rid", "model": "actual", "provider": "host", "choices": [{"delta": values}]}

        first = delta(content="start")
        reasoning = delta(
            reasoning_details=[{"type": "reasoning.text", "text": "idea", "format": "opaque", "signature": "sig"}]
        )
        calls = [
            delta(tool_calls=[{"index": 0, "id": "cid", "function": {"name": "Read", "arguments": "{"}}]),
            delta(tool_calls=[{"index": 0, "function": {"arguments": "}"}}]),
        ]
        tail = {
            "usage": {
                "prompt_tokens": 11,
                "completion_tokens": 3,
                "total_tokens": 14,
                "prompt_tokens_details": {"cached_tokens": 5},
                "completion_tokens_details": {"reasoning_tokens": 2},
            },
            "choices": [],
        }
        yield [first]
        for reason in ("stop", "length", "tool_calls", "content_filter", "cancelled"):
            yield [
                first,
                reasoning,
                delta(reasoning="duplicate", content="end"),
                *(calls if reason == "tool_calls" else []),
                {"choices": [{"delta": {}, "finish_reason": reason}]},
                tail,
            ]
        end = {"choices": [{"delta": {}, "finish_reason": "stop"}]}
        for field in ("reasoning", "reasoning_content", "reasoning_text"):
            yield [delta(**{field: "idea"}), delta(**{field: " 2"}), first, end]
            yield [delta(content="reply", **{field: "idea"}), end]
            yield [delta(**{field: "old"}), delta(reasoning="new", reasoning_content="priority"), first, end]
        for detail in [
            {"type": "reasoning.text", "text": "a", "format": "fmt", "id": "id1"},
            {"type": "reasoning.summary", "summary": "sum", "format": "fmt", "id": "rs1"},
            {"type": "reasoning.encrypted", "data": "check", "format": "fmt", "id": "rs2"},
            {"type": "reasoning.text", "text": "a", "signature": "sig", "format": "MiniMax-response-v1"},
            {"type": "reasoning.text", "signature": "sig", "format": "opaque"},
            {"type": "reasoning.text", "text": ""},
            {"type": "other", "text": "x"},
        ]:
            yield [delta(reasoning_details=[detail]), delta(reasoning="more", reasoning_details=[detail]), first, end]
            yield [delta(reasoning="old"), delta(reasoning_details=[detail]), first, end]
        second = delta(tool_calls=[{"index": 1, "id": "other", "function": {"name": "Write", "arguments": "{"}}])
        close = delta(tool_calls=[{"index": 1, "function": {"arguments": "}"}}])
        delayed = [
            delta(tool_calls=[{"index": 0, "function": {"name": "Read", "arguments": "{"}}]),
            delta(tool_calls=[{"index": 0, "id": "cid", "function": {"arguments": "}"}}]),
        ]
        for body in ([calls[0], second, close, calls[1]], delayed, [calls[0], first, second], calls, [calls[0]]):
            for reason in ("stop", "length", "tool_calls"):
                yield [first, *body, {"choices": [{"delta": {}, "finish_reason": reason}]}]
        for usage in [
            {"cache_read_input_tokens": 3, "cache_creation_input_tokens": 7},
            {"prompt_cache_hit_tokens": 5},
            {"prompt_tokens_details": {"cached_tokens": 4, "cache_write_tokens": 3}},
        ]:
            yield [first, end, {"choices": [], "usage": {**tail["usage"], **usage}}]
        return
    if protocol in ("anthropic", "bedrock"):
        start = {
            "type": "message_start",
            "message": {
                "id": "rid",
                "usage": {
                    "input_tokens": 11,
                    "output_tokens": 0,
                    "cache_read_input_tokens": 3,
                    "cache_creation_input_tokens": 2,
                },
            },
        }
        events = [
            start,
            {"type": "content_block_start", "index": 0, "content_block": {"type": "thinking", "thinking": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "thinking_delta", "thinking": "idea"}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "signature_delta", "signature": "sig"}},
            {"type": "content_block_stop", "index": 0},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "始"}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "text_delta", "text": "终"}},
        ]
        yield events
        tool = [
            {
                "type": "content_block_start",
                "index": 2,
                "content_block": {"type": "tool_use", "name": "Read", "id": "cid", "input": {}},
            },
            {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": "{}"}},
            {"type": "content_block_stop", "index": 2},
        ]
        for reason in ("end_turn", "max_tokens", "tool_use", "stop_sequence", "cancelled"):
            yield [
                *events,
                *(tool if reason == "tool_use" else []),
                {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 3}},
                {"type": "message_stop"},
            ]
        text_start = {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "text", "text": "not a delta"},
        }
        thinking_start = {
            **events[1],
            "content_block": {"type": "thinking", "thinking": "unused", "signature": "signature"},
        }
        for body in [
            [text_start],
            [text_start, events[-1]],
            [thinking_start, events[4]],
            [*events[1:4], events[3], events[4]],
            [*events[1:5], *events[1:5]],
            [*events[1:3], events[4], events[3], events[-1]],
            [events[-1], events[2], events[-1]],
            [tool[0], tool[-1]],
            tool[:2],
            [{**tool[0], "content_block": {**tool[0]["content_block"], "input": {"path": "p"}}}, tool[-1]],
        ]:
            yield [
                start,
                *body,
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 4}},
                {"type": "message_stop"},
            ]
        yield [start, events[-1], {"type": "message_stop"}]
        for reason in ("refusal", "error", "content_filter", "canceled", "unknown"):
            yield [
                start,
                events[-1],
                {"type": "message_delta", "delta": {"stop_reason": reason}, "usage": {"output_tokens": 3}},
                {"type": "message_stop"},
            ]
        return
    if protocol == "google":
        front = {
            "responseId": "rid",
            "modelVersion": "actual",
            "candidates": [
                {
                    "content": {
                        "parts": [{"text": "idea", "thought": True, "thoughtSignature": "QUJD"}, {"text": "reply"}]
                    }
                }
            ],
        }
        call = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {"id": "cid", "name": "Read", "args": {"p": "a"}},
                                "thoughtSignature": "QUJD",
                            }
                        ]
                    }
                }
            ]
        }
        yield [{"responseId": "rid", "candidates": [{"content": {"parts": [{"text": "prefix"}]}}]}]
        for reason in ("STOP", "MAX_TOKENS", "SAFETY", "OTHER"):
            yield [
                front,
                call,
                {
                    "candidates": [{"finishReason": reason}],
                    "usageMetadata": {
                        "promptTokenCount": 11,
                        "candidatesTokenCount": 3,
                        "thoughtsTokenCount": 2,
                        "totalTokenCount": 16,
                    },
                },
            ]
        thought = {"text": "idea", "thought": True}
        signature = {"thoughtSignature": "QUJD"}
        function = {"functionCall": {"id": "a", "name": "Read", "args": {"key": "a"}}}
        plain = {"text": "answer"}
        for parts in [
            [thought, signature, plain],
            [signature, plain],
            [{**signature, **plain}],
            [{**signature, **thought}, plain],
            [thought, thought, plain, plain],
            [plain, thought, plain],
            [thought, {"text": "", **signature}, plain],
            [function, signature],
            [function, {"text": "", **signature}],
            [function, function],
        ]:
            yield [{**front, "candidates": [{"content": {"parts": parts}}]}, {"candidates": [{"finishReason": "STOP"}]}]
        for reason in (
            "IMAGE_SAFETY",
            "RECITATION",
            "SPII",
            "NO_IMAGE",
            "MALFORMED_FUNCTION_CALL",
            "UNEXPECTED_TOOL_CALL",
            "BLOCKLIST",
        ):
            yield [front, {"candidates": [{"finishReason": reason}]}]
        yield [{"promptFeedback": {"blockReason": "SAFETY", "blockReasonMessage": "blocked"}}]
        return
    created = {"type": "response.created", "response": {"id": "rid", "output": [], "created_at": 0}}
    text = {"type": "response.output_text.delta", "output_index": 0, "content_index": 0, "delta": "answer"}
    message = {
        "type": "message",
        "role": "assistant",
        "phase": "final_answer",
        "status": "completed",
        "content": [{"type": "output_text", "text": "answer", "annotations": []}],
    }
    complete = {"type": "response.output_item.done", "output_index": 0, "item": message}
    output = {
        "id": "rid",
        "created_at": 0,
        "status": "completed",
        "output": [message],
        "end_turn": True,
        "usage": {
            "input_tokens": 11,
            "output_tokens": 2,
            "total_tokens": 13,
            "input_tokens_details": {"cached_tokens": 7},
            "output_tokens_details": {"reasoning_tokens": 1},
        },
    }
    yield [created, text]
    yield [created, text, complete, {"type": "response.completed", "response": output}]
    for reason in ("max_output_tokens", "interrupted"):
        yield [
            created,
            text,
            complete,
            {
                "type": "response.incomplete",
                "response": {**output, "status": "incomplete", "incomplete_details": {"reason": reason}},
            },
        ]
    for tool in [
        {"type": "function_call", "name": "Read", "arguments": "{}"},
        {"type": "custom_tool_call", "name": "apply_patch", "input": "raw\npatch"},
    ]:
        item = {**tool, "call_id": "cid", "id": "tid"}
        yield [
            created,
            text,
            complete,
            {"type": "response.output_item.added", "output_index": 1, "item": item},
            {"type": "response.output_item.done", "output_index": 1, "item": item},
            {"type": "response.completed", "response": {**output, "output": [message, item]}},
        ]

    def event(kind: str, **fields: Any) -> Json:
        return {"type": "response." + kind, "output_index": 0, **fields}

    def finish(*items: Json) -> Json:
        return {"type": "response.completed", "response": {**output, "output": list(items)}}

    call = {"type": "function_call", "id": "f", "call_id": "c", "name": "Read", "arguments": '{"a":1}'}
    item = {
        "type": "reasoning",
        "id": "r",
        "summary": [{"type": "summary_text", "text": "thought"}],
        "encrypted_content": "opaque",
    }
    summary = event("reasoning_summary_text.delta", item_id="r", summary_index=0, delta="thought")
    add = event("output_item.added", item=call)
    args = event("function_call_arguments.delta", item_id="f", delta='{"a":1}')
    done = event("output_item.done", item=call)
    thought_done = event("output_item.done", item=item)
    for reason in ("max_output_tokens", "max_tokens", "safety", "cancelled", "aborted", "interrupted", "unknown"):
        failed = {**output, "status": "incomplete", "incomplete_details": {"reason": reason}}
        yield [created, text, {"type": "response.incomplete", "response": {**failed, "output": []}}]
        yield [created, add, args, {"type": "response.incomplete", "response": {**failed, "output": [call]}}]
    for turn in [
        [finish(message)],
        [text, finish(message)],
        [complete, finish(message)],
        [text, complete, complete, finish(message)],
        [event("output_item.added", item=message), text, finish(message)],
        [add, args, done, finish(call)],
        [add, args, finish(call)],
        [finish(call)],
        [done, finish(call)],
        [done, {**done, "output_index": 1}, finish(call)],
        [event("output_item.added", item=item), summary, thought_done, finish(item)],
        [event("output_item.added", item=item), thought_done, finish(item)],
        [summary, summary, thought_done, finish(item)],
        [thought_done, finish(item)],
        [finish(item)],
        [text, event("output_text.done", content_index=0, text="answer"), finish()],
        [{"type": "error", "error": {"code": "server_error", "message": "busy"}}],
        [
            {
                "type": "response.failed",
                "response": {"id": "rid", "status": "failed", "error": {"code": "server_error", "message": "busy"}},
            }
        ],
    ]:
        yield [created, *turn]


def stream_fixtures() -> Iterator[dict[str, Any]]:
    for protocol in ("openai", "openrouter", "anthropic", "bedrock", "responses", "chatgpt_oauth", "google"):
        for events in event_cases(protocol):
            yield {
                "model": {"protocol": protocol, "model_id": "test", "max_tokens": 321, "context_limit": 1000},
                "events": events,
            }


async def expected_stream(case: dict[str, Any]) -> dict[str, Any]:
    model = case["model"]
    protocol = model["protocol"]
    param = LLMCallParameter.model_validate(
        {"input": [], **{k: v for k, v in model.items() if k in LLMCallParameter.model_fields}}
    )
    common: dict[str, Any] = {"param": param, "metadata_tracker": MetadataTracker()}

    async def chunks() -> AsyncIterator[Any]:
        for event in case["events"]:
            if protocol in ("openai", "openrouter"):
                yield construct_openai(value=event, type_=ChatCompletionChunk)
            elif protocol in ("responses", "chatgpt_oauth"):
                yield construct_openai(value=event, type_=cast(Any, ResponseStreamEvent))
            elif protocol == "google":
                yield types.GenerateContentResponse.model_validate(event)
            else:
                yield construct_anthropic(value=event, type_=cast(Any, BetaRawMessageStreamEvent))

    async def awaited() -> AsyncIterator[Any]:
        return chunks()

    if protocol in ("openai", "openrouter"):
        router_mode = protocol == "openrouter"
        parser = ChatReasoningParser(param_model="test", allow_plaintext_fallback=not router_mode)
        stream = OpenAILLMStream(
            cast(Any, chunks()),
            reasoning_handler=parser,
            provider_prefix="openrouter/" if router_mode else "",
            **common,
        )
    elif protocol in ("responses", "chatgpt_oauth"):
        stream = responses.ResponsesLLMStream(chunks(), **common)
    elif protocol == "google":
        stream = google.GoogleLLMStream(chunks(), state=google.GoogleStreamStateManager(param_model="test"), **common)
    else:
        stream = anthropic.AnthropicLLMStream(awaited(), **common)
    events: list[dict[str, Any]] = []
    final: dict[str, Any] = {}
    async for item in stream:
        if isinstance(item, message.ToolCallStartDelta):
            events.append({"type": "tool", "call_id": item.call_id, "tool_name": item.name})
        elif isinstance(item, (message.AssistantTextDelta, message.ThinkingTextDelta)):
            events.append(
                {"type": "text" if isinstance(item, message.AssistantTextDelta) else "thinking", "text": item.content}
            )
        elif isinstance(item, message.StreamErrorItem) or (isinstance(item, message.AssistantMessage) and not final):
            final = item.model_dump(mode="json", exclude_none=True)
    return {"events": events, "result": final}


def stable_stream(record: dict[str, Any]) -> dict[str, Any]:
    result = record["result"]
    if "error" in result:
        # The transport may enrich the message with independent diagnostic text.
        result = {field: result.get(field) for field in ("error_kind", "retryable")}
    else:
        result = {
            key: value
            for key, value in result.items()
            if key in {"response_id", "role", "parts", "phase", "end_turn", "stop_reason", "usage"}
        }
        for key in ("created_at", "first_token_latency_ms", "throughput_tps"):
            result["usage"].pop(key, None)
    return {
        "result": result,
        "events": [
            {k: v for k, v in e.items() if k not in {"phase", "response_id"}}
            for e in record["events"]
            if e["type"] != "tool_input"
        ],
    }


def build(stage: Path, entry: str = "driver.blood") -> Path:
    binary = stage / "compare"
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", Path(__file__).with_name(entry), binary, "llm"],
        check=True,
        timeout=180,
    )
    return binary


def run(driver: Path, stream_mode: bool = False) -> None:
    cases = list(stream_fixtures() if stream_mode else fixtures())
    result = subprocess.run(
        [driver], input="".join(json.dumps(row) + "\n" for row in cases), text=True, capture_output=True, check=True
    )
    failed = 0
    for n, (case, line) in enumerate(zip(cases, result.stdout.splitlines(), strict=True)):
        wire = json.loads(line)
        if stream_mode:
            wanted = stable_stream(asyncio.run(expected_stream(case)))
            got = stable_stream(wire)
        else:
            wanted = json.loads(json.dumps(expected(case)))
            got = wire.get("body", wire)
            if case["model"]["protocol"] in ("anthropic", "bedrock"):
                assert wire["request_image_hashes"] == list(request_image_hashes(wanted["messages"]))
        if wanted != got:
            failed += 1
            print(f"#{n} {case['model']['protocol']} {case['model']['model_id']}")
            if failed <= 4:
                left, right = (json.dumps(obj, indent=2, sort_keys=True).splitlines() for obj in (wanted, got))
                print("\n".join(unified_diff(left, right, "python", "blood", n=1)))
    kind = "stream reductions" if stream_mode else "wire bodies"
    print(f"{len(cases) - failed}/{len(cases)} native Blood {kind} match the Python adapters")
    if failed:
        raise SystemExit(1)


def check_failures(driver: Path) -> None:
    # Check precedence when the numeric HTTP status conflicts with the provider's code.
    codes = [
        "unknown",
        "authentication_error",
        "permission_denied",
        "insufficient_quota",
        "credit_balance_exhausted",
        "organization_spend_limit_exceeded",
        "usage_not_included",
        "budget_reached",
        "flex_unavailable",
        "cyber_policy",
        "bio_policy",
        "misalignment_policy_violation",
        "invalid_request_error",
        "invalid_request",
        "invalid_prompt",
        "model_not_found",
        "previous_response_not_found",
        "rate_limit_error",
        "rate_limit_exceeded",
        "resource_exhausted",
        "slow_down",
        "timeout",
        "request_timeout",
        "server_error",
        "api_error",
        "overloaded_error",
        "server_is_overloaded",
        "policy_capacity_unavailable",
        "websocket_connection_limit_reached",
    ]
    hints = ["120", "1.75", "0", "-1", "NaN", "", "bad-date"]
    rows: list[Json] = []
    expected: list[Json] = []
    for status in (None, 400, 401, 403, 404, 408, 422, 429, 500, 503):
        for index, code in enumerate(codes):
            hint = hints[index % len(hints)]
            detail = "Busy. Try again in 25 milliseconds." if index % 2 else "Model error."
            partial = "partial 文本" if index % 3 else ""
            error = message.StreamErrorItem.from_provider_error(detail, status_code=status, code=code, retry_after=hint)
            rows.append(
                {
                    "status": status,
                    "failure": {"error": {"code": code, "message": detail}},
                    "retry_after": hint,
                    "partial": partial,
                }
            )
            expected.append(
                {
                    "failure": error.model_dump(exclude={"created_at"}, exclude_none=True),
                    "prompt": build_stream_error_continuation_prompt(partial) if partial else "",
                }
            )
    assert_failures(driver, rows, expected)
    print(f"{len(rows)}/{len(rows)} native Blood persisted errors and continuation prompts match Python")


def check_http_errors(driver: Path) -> None:
    rows: list[Json] = []
    expected: list[Json] = []
    details = [
        {
            "error": {
                "message": "fixture rejected the prompt",
                "type": "invalid_request_error",
                "code": "invalid_prompt",
            }
        },
        {
            "error": {
                "type": "invalid_request_error",
                "message": "It's 'mixed' \"quotes\" and\n中文 \\ path.",
                "param": None,
                "code": None,
            }
        },
        {"error": {"message": "Try again in 250 milliseconds.", "code": "rate_limit_exceeded"}},
        {"error": {"message": "test failure", "code": "insufficient_quota"}},
        {"error": {"message": "test failure", "code": "subscription_sharing_usage_limit_exceeded"}},
        {"error": {"message": "test failure", "code": "subscription_sharing_usage_unavailable"}},
        {"type": "GoUsageLimitError", "message": "Go usage limit exceeded"},
        {"error": {"code": 402, "message": "Insufficient credits"}},
        {"error": "busy"},
    ]

    def reply(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers={"Retry-After": "2"}, json=body)

    http = httpx.Client(transport=httpx.MockTransport(reply), trust_env=False)
    with OpenAI(api_key="fake", base_url="http://127.0.0.1:9/v1", max_retries=0, http_client=http) as client:
        for status in (400, 401, 403, 404, 408, 409, 422, 429, 451, 500, 503):
            for body in details:
                try:
                    client.chat.completions.create(model="fixture", messages=[])
                except APIStatusError as exc:
                    error = provider_exception_item(exc)
                    for name in ("openai", "openrouter", "responses", "chatgpt_oauth"):
                        item = error.model_dump(exclude={"created_at"}, exclude_none=True)
                        if name == "chatgpt_oauth":
                            item["error"] = chatgpt._usage_limit_message(exc)
                        rows.append(
                            {
                                "model": {"protocol": name},
                                "http_error": True,
                                "status": status,
                                "failure": body,
                                "retry_after": "2",
                            }
                        )
                        expected.append({"failure": item, "prompt": ""})
                else:
                    raise AssertionError(f"Expected an SDK exception for HTTP {status}")
    assert_failures(driver, rows, expected)
    print(f"{len(rows)}/{len(rows)} native HTTP diagnostics and classification match Python SDK errors")


def assert_failures(driver: Path, rows: list[Json], expected: list[Json]) -> None:
    result = subprocess.run(
        [driver], input="".join(json.dumps(row) + "\n" for row in rows), text=True, capture_output=True, check=True
    )
    for row, wanted, line in zip(rows, expected, result.stdout.splitlines(), strict=True):
        got = json.loads(line)
        assert got["failure"].pop("created_at")
        assert got == wanted, (row, wanted, got)


def check_compression(driver: Path) -> None:
    model = {"protocol": "responses", "model_id": "gpt-5", "api_key": "fake"}
    request = {"model": model, "system": "哈" * 2000 + " hello" * 2000, "http_body": True}
    result = subprocess.run([driver], input=json.dumps(request) + "\n", capture_output=True, text=True, check=True)
    record = json.loads(result.stdout)
    assert record["zstd"]
    encoded = base64.b64decode(record["wire"])
    payload = zstandard.ZstdDecompressor().decompress(encoded, max_output_size=100_000)
    assert json.loads(payload) == record["body"] and len(encoded) < len(payload)
    print(f"Native zstd interoperates with libzstd ({len(payload)} B -> {len(encoded)} B)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=Path, help="Use an existing native test driver")
    parsed = parser.parse_args()
    for variable in ("KLAUDE_OPENAI_FREEFORM", "KLAUDE_OPENROUTER_DEBUG_ECHO"):
        os.environ.pop(variable, None)
    with tempfile.TemporaryDirectory(prefix="klaude-llm-") as tmp:
        driver = parsed.driver or build(Path(tmp))
        run(driver)
        run(driver, stream_mode=True)
        check_failures(driver)
        check_http_errors(driver)
        check_compression(driver)
