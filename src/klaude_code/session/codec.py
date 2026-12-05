from __future__ import annotations

import json
from typing import Any, cast, get_args

from pydantic import BaseModel, ValidationError
from pydantic_core import from_json

from klaude_code.protocol import message


def _flatten_union(tp: object) -> list[object]:
    args = list(get_args(tp))
    if not args:
        return [tp]
    flattened: list[object] = []
    for arg in args:
        flattened.extend(_flatten_union(arg))
    return flattened


def _build_type_registry() -> dict[str, type[BaseModel]]:
    registry: dict[str, type[BaseModel]] = {}
    for tp in _flatten_union(message.HistoryEvent):
        if not isinstance(tp, type) or not issubclass(tp, BaseModel):
            continue
        registry[tp.__name__] = tp
    # Older logs used the runtime subclass name for foreground Bash results.
    registry["ToolResultWithOutputPath"] = message.ToolResultMessage
    return registry


_CONVERSATION_ITEM_TYPES: dict[str, type[BaseModel]] = _build_type_registry()


def _conversation_item_type_name(item: message.HistoryEvent) -> str:
    if isinstance(item, message.ToolResultMessage):
        return message.ToolResultMessage.__name__
    return type(item).__name__


def encode_conversation_item(item: message.HistoryEvent) -> dict[str, Any]:
    return {"type": _conversation_item_type_name(item), "data": item.model_dump(mode="json", exclude_none=True)}


def decode_conversation_item(obj: dict[str, Any]) -> message.HistoryEvent | None:
    t = obj.get("type")
    data = obj.get("data", {})
    if not isinstance(t, str) or not isinstance(data, dict):
        return None
    payload = cast(dict[str, Any], data)
    cls = _CONVERSATION_ITEM_TYPES.get(t)
    if cls is None:
        return None
    try:
        item = cls.model_validate(payload, context={"allow_reserved_message_ids": True})
    except (TypeError, ValidationError):
        if "ui_extra" not in payload:
            return None
        data_without_ui_extra: dict[str, Any] = dict(payload)
        data_without_ui_extra["ui_extra"] = None
        try:
            item = cls.model_validate(data_without_ui_extra, context={"allow_reserved_message_ids": True})
        except (TypeError, ValidationError):
            return None
    # Return is a BaseModel instance from the registry; cast to HistoryEvent union.
    return cast(message.HistoryEvent, item)


def encode_jsonl_line(item: message.HistoryEvent) -> str:
    data = item.model_dump_json(exclude_none=True)
    if "null" in data:
        # Preserve non-finite floats, which Pydantic's JSON serializer writes as null.
        data = json.dumps(item.model_dump(mode="json", exclude_none=True), ensure_ascii=False, separators=(",", ":"))
    return f'{{"type":"{_conversation_item_type_name(item)}","data":{data}}}\n'


def decode_jsonl_envelope(line: str | bytes) -> dict[str, Any] | None:
    try:
        obj = from_json(line, cache_strings="keys")
    except ValueError:
        # Keep legacy whitespace, escaped surrogates, and deeper nesting support.
        text = line.decode("utf-8") if isinstance(line, bytes) else line
        try:
            obj = json.loads(text.strip())
        except (ValueError, RecursionError):
            return None
    if not isinstance(obj, dict):
        return None
    return cast(dict[str, Any], obj)


def decode_jsonl_line(line: str) -> message.HistoryEvent | None:
    envelope = decode_jsonl_envelope(line)
    return None if envelope is None else decode_conversation_item(envelope)
