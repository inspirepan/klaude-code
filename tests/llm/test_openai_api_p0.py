from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Sequence
from typing import Any, cast

from openai._models import construct_type_unchecked
from openai.types import responses

from klaude_code.agent.cache_break_detection import compute_cache_waste
from klaude_code.llm.openai_responses.client import ResponsesLLMStream
from klaude_code.llm.openai_responses.input import convert_history_to_input
from klaude_code.llm.stream import provider_exception_item
from klaude_code.llm.usage import MetadataTracker
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import resolve_openai_image_detail, supports_image_detail_original
from klaude_code.protocol.models import Usage


class _ListAsyncIterator:
    def __init__(self, items: Sequence[object]) -> None:
        self._items = list(items)
        self._index = 0

    def __aiter__(self) -> _ListAsyncIterator:
        return self

    async def __anext__(self) -> object:
        if self._index >= len(self._items):
            raise StopAsyncIteration
        item = self._items[self._index]
        self._index += 1
        return item


def _stream_event(value: dict[str, Any]) -> responses.ResponseStreamEvent:
    return cast(
        responses.ResponseStreamEvent,
        construct_type_unchecked(value=value, type_=cast(Any, responses.ResponseStreamEvent)),
    )


def _collect_stream(stream: object) -> list[message.LLMStreamItem]:
    async def _collect() -> list[message.LLMStreamItem]:
        items: list[message.LLMStreamItem] = []
        iterator = cast(AsyncIterator[message.LLMStreamItem], stream)
        async for item in iterator:
            items.append(item)
        return items

    return asyncio.run(_collect())


def test_per_segment_phase_and_partial_answer_round_trip() -> None:
    events = [
        _stream_event(
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "sequence_number": 1,
                "item": {
                    "type": "message",
                    "id": "msg_1",
                    "role": "assistant",
                    "status": "in_progress",
                    "phase": "commentary",
                    "content": [],
                },
            }
        ),
        _stream_event(
            {
                "type": "response.output_text.delta",
                "output_index": 0,
                "content_index": 0,
                "sequence_number": 2,
                "delta": "checking files",
            }
        ),
        _stream_event(
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "sequence_number": 3,
                "item": {
                    "type": "message",
                    "id": "msg_2",
                    "role": "assistant",
                    "status": "in_progress",
                    "phase": "partial_answer",
                    "content": [],
                },
            }
        ),
        _stream_event(
            {
                "type": "response.output_text.delta",
                "output_index": 1,
                "content_index": 0,
                "sequence_number": 4,
                "delta": "intermediate result",
            }
        ),
        _stream_event(
            {
                "type": "response.output_item.added",
                "output_index": 2,
                "sequence_number": 5,
                "item": {
                    "type": "message",
                    "id": "msg_3",
                    "role": "assistant",
                    "status": "in_progress",
                    "phase": "final_answer",
                    "content": [],
                },
            }
        ),
        _stream_event(
            {
                "type": "response.output_text.delta",
                "output_index": 2,
                "content_index": 0,
                "sequence_number": 6,
                "delta": "done!",
            }
        ),
        _stream_event(
            {
                "type": "response.completed",
                "sequence_number": 7,
                "response": {
                    "id": "resp_1",
                    "created_at": 0,
                    "status": "completed",
                    "end_turn": True,
                    "output": [],
                },
            }
        ),
    ]
    param = llm_param.LLMCallParameter(input=[], model_id="gpt-5.4", session_id="s1", tools=[])
    stream = ResponsesLLMStream(cast(Any, _ListAsyncIterator(events)), param=param, metadata_tracker=MetadataTracker())
    items = _collect_stream(stream)
    assistant = next(item for item in items if isinstance(item, message.AssistantMessage))
    assert assistant.phase == "final_answer"
    assert assistant.end_turn is True

    text_parts = [part for part in assistant.parts if isinstance(part, message.TextPart)]
    assert [(part.text, part.phase) for part in text_parts] == [
        ("checking files", "commentary"),
        ("intermediate result", "partial_answer"),
        ("done!", "final_answer"),
    ]

    wire_items = convert_history_to_input([assistant], model_name="gpt-5.4")
    assistant_wire = [
        cast(dict[str, Any], item)
        for item in wire_items
        if isinstance(item, dict) and item.get("type") == "message" and item.get("role") == "assistant"
    ]
    assert [item["phase"] for item in assistant_wire] == ["commentary", "partial_answer", "final_answer"]


def test_openai_image_detail_selection() -> None:
    assert supports_image_detail_original("gpt-5.4") is True
    assert supports_image_detail_original("openai/gpt-6-sol:xhigh") is True
    assert supports_image_detail_original("gpt-5.1") is False
    assert resolve_openai_image_detail("gpt-5.4") == "original"
    assert resolve_openai_image_detail("gpt-5.1") == "high"
    assert resolve_openai_image_detail("gpt-4.1") == "auto"

    history: list[message.Message] = [
        message.UserMessage(parts=[message.ImageURLPart(url="https://example.com/a.png")]),
        message.ToolResultMessage(
            call_id="c1",
            tool_name="Read",
            status="success",
            output_text="ok",
            parts=[message.ImageURLPart(url="https://example.com/b.png")],
        ),
    ]
    gpt54_items = cast(list[dict[str, Any]], convert_history_to_input(history, model_name="gpt-5.4"))
    assert gpt54_items[0]["content"][0]["detail"] == "original"
    assert gpt54_items[1]["output"][1]["detail"] == "original"

    gpt41_items = cast(list[dict[str, Any]], convert_history_to_input(history, model_name="gpt-4.1"))
    assert gpt41_items[0]["content"][0]["detail"] == "auto"


def test_provider_error_classification_and_retry_after_message() -> None:
    quota = message.StreamErrorItem.from_provider_error("quota exceeded", code="insufficient_quota")
    assert quota.error_kind == "quota"
    assert quota.retryable is False

    flex = message.StreamErrorItem.from_provider_error("flex down", code="flex_unavailable")
    assert flex.error_kind == "flex_unavailable"
    assert flex.retryable is False

    slow = message.StreamErrorItem.from_provider_error(
        "Rate limit reached, please try again in 450ms.",
        code="slow_down",
    )
    assert slow.error_kind == "rate_limit"
    assert slow.retryable is True
    assert slow.retry_after_s == 0.45

    overloaded = message.StreamErrorItem.from_provider_error(
        "Server busy, try again in 12.5 seconds",
        code="server_is_overloaded",
    )
    assert overloaded.error_kind == "server"
    assert overloaded.retryable is True
    assert overloaded.retry_after_s == 12.5

    class _FakeResp:
        def __init__(self) -> None:
            self.status_code = 503
            self.headers = {"x-request-id": "req_abc123"}

    class _FakeExc(Exception):
        def __init__(self, msg: str) -> None:
            super().__init__(msg)
            self.response = _FakeResp()

    err = provider_exception_item(_FakeExc("service unavailable"))
    assert "[request_id=req_abc123]" in err.error
    assert err.retryable is True


def test_compute_cache_waste_accounts_for_compaction_and_cache_warm() -> None:
    step1 = message.AssistantMessage(
        parts=[message.TextPart(text="a")],
        usage=Usage(
            input_tokens=20_000,
            cached_tokens=0,
            input_cost=0.06,
            cache_read_cost=0.0,
        ),
    )
    # 15k missed out of 20k expected
    step2 = message.AssistantMessage(
        parts=[message.TextPart(text="b")],
        usage=Usage(
            input_tokens=22_000,
            cached_tokens=5_000,
            input_cost=0.051,  # 17_000 * $3/M
            cache_read_cost=0.0015,  # 5_000 * $0.3/M
        ),
    )
    compaction = message.CompactionEntry(summary="s", first_kept_index=2)
    step3 = message.AssistantMessage(
        parts=[message.TextPart(text="c")],
        usage=Usage(input_tokens=8_000, cached_tokens=0, input_cost=0.024),
    )
    warm = message.LLMRequestEntry(
        kind="cache_warm",
        usage=Usage(input_tokens=8_000, cached_tokens=8_000),
    )
    # Fully cached after warm -> no waste
    step4 = message.AssistantMessage(
        parts=[message.TextPart(text="d")],
        usage=Usage(input_tokens=9_000, cached_tokens=8_000, input_cost=0.003, cache_read_cost=0.0024),
    )

    stats = compute_cache_waste([step1, step2, compaction, step3, warm, step4])
    assert stats.miss_count == 1
    assert stats.missed_tokens == 15_000
    assert stats.missed_cost > 0.03
    assert stats.currency == "USD"
