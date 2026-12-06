"""Characterization tests for ChatReasoningParser used by chat-completions streaming."""

from __future__ import annotations

from types import SimpleNamespace

from klaude_code.llm.openai_compatible.stream import ChatReasoningParser, ReasoningDeltaResult
from klaude_code.protocol import message


def test_default_parser_plain_text_reasoning_content() -> None:
    parser = ChatReasoningParser(param_model="m")
    result = parser.on_delta(SimpleNamespace(reasoning_content="thinking"))
    assert result.handled is True
    assert result.outputs == ["thinking"]
    assert result.reasoning_field == "reasoning_content"


def test_default_parser_picks_first_field_and_sticks() -> None:
    parser = ChatReasoningParser(param_model="m")
    parser.on_delta(SimpleNamespace(reasoning="r1"))
    result = parser.on_delta(SimpleNamespace(reasoning="r2"))
    assert result.reasoning_field == "reasoning"


def test_default_parser_no_reasoning_returns_unhandled() -> None:
    parser = ChatReasoningParser(param_model="m")
    result = parser.on_delta(SimpleNamespace(content="hi"))
    assert result == ReasoningDeltaResult(handled=False, outputs=[])


def test_default_parser_reasoning_details_take_priority() -> None:
    parser = ChatReasoningParser(param_model="m")
    delta = SimpleNamespace(
        reasoning_content="plain",
        reasoning_details=[{"type": "reasoning.text", "text": "structured", "format": "fmt-v1", "id": "rid"}],
    )
    result = parser.on_delta(delta)
    assert result.handled is True
    assert result.outputs == ["structured"]
    assert result.reasoning_field == "reasoning_details"
    assert result.reasoning_format == "fmt-v1"
    assert result.reasoning_id == "rid"


def test_default_parser_reasoning_details_encrypted_produces_signature_part() -> None:
    parser = ChatReasoningParser(param_model="m")
    delta = SimpleNamespace(
        reasoning_details=[{"type": "reasoning.encrypted", "data": "enc", "format": "f", "id": "x"}],
    )
    result = parser.on_delta(delta)
    assert len(result.outputs) == 1
    part = result.outputs[0]
    assert isinstance(part, message.ThinkingSignaturePart)
    assert part.signature == "enc"
    assert part.format == "f"
    assert part.id == "x"
    assert part.model_id == "m"


def test_default_parser_swallows_malformed_detail_items() -> None:
    parser = ChatReasoningParser(param_model="m")
    delta = SimpleNamespace(
        reasoning_details=[
            {"type": 12345},
            {"type": "reasoning.text", "text": "ok"},
        ],
    )
    result = parser.on_delta(delta)
    assert result.handled is True
    assert result.outputs == ["ok"]


def test_default_parser_once_details_seen_plain_text_ignored() -> None:
    parser = ChatReasoningParser(param_model="m")
    parser.on_delta(SimpleNamespace(reasoning_details=[{"type": "reasoning.text", "text": "a"}]))
    result = parser.on_delta(SimpleNamespace(reasoning_content="plain"))
    assert result.handled is False
    assert result.outputs == []


def test_openrouter_parser_no_details_unhandled() -> None:
    parser = ChatReasoningParser(param_model="m", allow_plaintext_fallback=False)
    result = parser.on_delta(SimpleNamespace(content="hi", reasoning_content="ignored"))
    assert result.handled is False
    assert result.outputs == []


def test_openrouter_parser_text_with_signature() -> None:
    parser = ChatReasoningParser(param_model="m", allow_plaintext_fallback=False)
    delta = SimpleNamespace(
        reasoning_details=[
            {"type": "reasoning.text", "text": "thinking", "signature": "sig-1", "format": "anthropic", "id": "rid"}
        ]
    )
    result = parser.on_delta(delta)
    assert result.handled is True
    assert result.outputs[0] == "thinking"
    sig = result.outputs[1]
    assert isinstance(sig, message.ThinkingSignaturePart)
    assert sig.signature == "sig-1"
    assert sig.format == "anthropic"
    assert sig.id == "rid"
    assert result.reasoning_format == "anthropic"


def test_openrouter_parser_encrypted_produces_signature_from_data() -> None:
    parser = ChatReasoningParser(param_model="m", allow_plaintext_fallback=False)
    delta = SimpleNamespace(
        reasoning_details=[{"type": "reasoning.encrypted", "data": "enc-data", "format": "openai", "id": "e1"}]
    )
    result = parser.on_delta(delta)
    assert result.handled is True
    parts = [o for o in result.outputs if isinstance(o, message.ThinkingSignaturePart)]
    assert len(parts) == 1
    assert parts[0].signature == "enc-data"
    assert parts[0].format == "openai"


def test_openrouter_parser_swallows_malformed_items() -> None:
    parser = ChatReasoningParser(param_model="m", allow_plaintext_fallback=False)
    delta = SimpleNamespace(
        reasoning_details=[
            {"type": 999},
            {"type": "reasoning.text", "text": "kept"},
        ]
    )
    result = parser.on_delta(delta)
    assert result.handled is True
    assert "kept" in result.outputs
