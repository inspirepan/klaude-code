# pyright: reportReturnType=false
# pyright: reportArgumentType=false
# pyright: reportUnknownMemberType=false
# pyright: reportAttributeAccessIssue=false
# pyright: reportUnknownVariableType=false

import hashlib
import json
from collections.abc import Iterable, Iterator
from typing import Literal, cast

from anthropic.types.beta.beta_base64_image_source_param import BetaBase64ImageSourceParam
from anthropic.types.beta.beta_cache_control_ephemeral_param import BetaCacheControlEphemeralParam
from anthropic.types.beta.beta_content_block_param import BetaContentBlockParam
from anthropic.types.beta.beta_image_block_param import BetaImageBlockParam
from anthropic.types.beta.beta_message_param import BetaMessageParam
from anthropic.types.beta.beta_text_block_param import BetaTextBlockParam
from anthropic.types.beta.beta_thinking_block_param import BetaThinkingBlockParam
from anthropic.types.beta.beta_tool_param import BetaToolParam
from anthropic.types.beta.beta_tool_result_block_param import BetaToolResultBlockParam
from anthropic.types.beta.beta_tool_use_block_param import BetaToolUseBlockParam
from anthropic.types.beta.beta_url_image_source_param import BetaURLImageSourceParam

from klaude_code.llm.image import (
    ANTHROPIC_MANY_IMAGE_DIMENSION,
    ANTHROPIC_MANY_IMAGE_THRESHOLD,
    MAX_IMAGE_DIMENSION,
    parse_data_url,
)
from klaude_code.llm.input_common import (
    DeveloperAttachment,
    ImagePart,
    apply_inline_image_budget,
    attach_developer_messages,
    count_images,
    image_part_to_request_url,
    merge_attachment_text,
    missing_image_placeholder,
    request_json_size_bytes,
    split_thinking_parts,
)
from klaude_code.llm.json_stable import canonicalize_json
from klaude_code.prompts.messages import EMPTY_TOOL_OUTPUT_MESSAGE
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import (
    is_deepseek_model,
    model_supports_eager_input_streaming,
    model_supports_unsigned_thinking,
)
from klaude_code.protocol.system_prompt import split_system_prompt_for_cache

AllowedMediaType = Literal["image/png", "image/jpeg", "image/gif", "image/webp"]
type _RequestBlock = (
    BetaTextBlockParam | BetaImageBlockParam | BetaToolResultBlockParam | BetaToolUseBlockParam | BetaThinkingBlockParam
)
_INLINE_IMAGE_MEDIA_TYPES: tuple[AllowedMediaType, ...] = (
    "image/png",
    "image/jpeg",
    "image/gif",
    "image/webp",
)

_MAX_REQUEST_IMAGES = 100
_REQUEST_BYTE_LIMIT = 20_000_000
_REQUEST_TRIM_TARGET_BYTES = 15 * 1024 * 1024


class AnthropicRequestTooLargeError(ValueError):
    """The request still exceeds the byte limit after removing inline images."""


def _image_part_to_block(image: ImagePart, *, max_dimension: int) -> BetaImageBlockParam | None:
    url = image_part_to_request_url(image, max_dimension=max_dimension)
    if url is None:
        return None
    if url.startswith("data:"):
        media_type, base64_payload, _ = parse_data_url(url)
        if media_type not in _INLINE_IMAGE_MEDIA_TYPES:
            raise ValueError(f"Unsupported inline image media type: {media_type}")
        source = cast(
            BetaBase64ImageSourceParam,
            {
                "type": "base64",
                "media_type": media_type,
                "data": base64_payload,
            },
        )
        return {"type": "image", "source": source}

    source_url: BetaURLImageSourceParam = {"type": "url", "url": url}
    return {"type": "image", "source": source_url}


def _user_message_to_message(
    msg: message.UserMessage,
    attachment: DeveloperAttachment,
    *,
    max_dimension: int,
) -> BetaMessageParam:
    blocks: list[BetaTextBlockParam | BetaImageBlockParam] = []
    if attachment.prefix_text:
        blocks.append(cast(BetaTextBlockParam, {"type": "text", "text": attachment.prefix_text}))
    for part in msg.parts:
        if isinstance(part, message.TextPart):
            blocks.append(cast(BetaTextBlockParam, {"type": "text", "text": part.text}))
        elif isinstance(part, (message.ImageURLPart, message.ImageFilePart)):
            block = _image_part_to_block(part, max_dimension=max_dimension)
            if block is not None:
                blocks.append(block)
            else:
                blocks.append(cast(BetaTextBlockParam, {"type": "text", "text": missing_image_placeholder(part)}))
    if attachment.text:
        blocks.append(cast(BetaTextBlockParam, {"type": "text", "text": attachment.text}))
    for image in attachment.images:
        if (block := _image_part_to_block(image, max_dimension=max_dimension)) is not None:
            blocks.append(block)
        else:
            blocks.append(cast(BetaTextBlockParam, {"type": "text", "text": missing_image_placeholder(image)}))
    if not blocks:
        blocks.append(cast(BetaTextBlockParam, {"type": "text", "text": ""}))
    return {"role": "user", "content": blocks}


def _tool_message_to_block(
    msg: message.ToolResultMessage,
    attachment: DeveloperAttachment,
    *,
    max_dimension: int,
) -> BetaToolResultBlockParam:
    """Convert a single tool result message to a tool_result block."""
    tool_content: list[BetaTextBlockParam | BetaImageBlockParam] = []
    merged_text = merge_attachment_text(
        msg.output_text or EMPTY_TOOL_OUTPUT_MESSAGE,
        attachment.text,
        prefix_text=attachment.prefix_text,
    )
    tool_content.append(cast(BetaTextBlockParam, {"type": "text", "text": merged_text}))
    for image in [part for part in msg.parts if isinstance(part, (message.ImageURLPart, message.ImageFilePart))]:
        if (block := _image_part_to_block(image, max_dimension=max_dimension)) is not None:
            tool_content.append(block)
        else:
            tool_content.append(cast(BetaTextBlockParam, {"type": "text", "text": missing_image_placeholder(image)}))
    for image in attachment.images:
        if (block := _image_part_to_block(image, max_dimension=max_dimension)) is not None:
            tool_content.append(block)
        else:
            tool_content.append(cast(BetaTextBlockParam, {"type": "text", "text": missing_image_placeholder(image)}))
    return {
        "type": "tool_result",
        "tool_use_id": msg.call_id,
        "is_error": msg.status != "success",
        "content": tool_content,
    }


def _tool_blocks_to_message(blocks: list[BetaToolResultBlockParam]) -> BetaMessageParam:
    """Convert one or more tool_result blocks to a single user message."""
    return {
        "role": "user",
        "content": blocks,
    }


def _assistant_message_to_message(msg: message.AssistantMessage, model_name: str | None) -> BetaMessageParam:
    content: list[BetaContentBlockParam] = []
    current_thinking_content: str | None = None
    native_thinking_parts, _ = split_thinking_parts(msg, model_name)
    native_thinking_ids = {id(part) for part in native_thinking_parts}
    has_native_thinking_text = any(isinstance(part, message.ThinkingTextPart) for part in native_thinking_parts)
    supports_unsigned = model_supports_unsigned_thinking(model_name)
    inserted_empty_deepseek_thinking = False

    def _append_tool_use_block(part: message.ToolCallPart) -> None:
        tool_input: dict[str, object] = {}
        if part.arguments_json:
            try:
                parsed = json.loads(part.arguments_json)
            except json.JSONDecodeError:
                parsed = {"_raw": part.arguments_json}
            tool_input = cast(dict[str, object], parsed) if isinstance(parsed, dict) else {"_value": parsed}

        content.append(
            cast(
                BetaToolUseBlockParam,
                {
                    "type": "tool_use",
                    "id": part.call_id,
                    "name": part.tool_name,
                    "input": tool_input,
                },
            )
        )

    def _degraded_thinking_block(text: str) -> BetaTextBlockParam | None:
        stripped = text.strip()
        if not stripped:
            return None
        return cast(
            BetaTextBlockParam,
            {
                "type": "text",
                "text": f"<thinking>\n{stripped}\n</thinking>",
            },
        )

    def _flush_thinking() -> None:
        nonlocal current_thinking_content
        if current_thinking_content is None:
            return
        if supports_unsigned:
            content.append(
                cast(
                    BetaContentBlockParam,
                    {"type": "thinking", "thinking": current_thinking_content},
                )
            )
        elif block := _degraded_thinking_block(current_thinking_content):
            content.append(block)
        current_thinking_content = None

    for part in msg.parts:
        if isinstance(part, message.ThinkingTextPart):
            if id(part) not in native_thinking_ids:
                if block := _degraded_thinking_block(part.text):
                    content.append(block)
                continue
            current_thinking_content = part.text
            continue
        if isinstance(part, message.ThinkingSignaturePart):
            if id(part) not in native_thinking_ids:
                continue
            if part.signature:
                content.append(
                    cast(
                        BetaContentBlockParam,
                        {
                            "type": "thinking",
                            "thinking": current_thinking_content or "",
                            "signature": part.signature,
                        },
                    )
                )
                current_thinking_content = None
            elif supports_unsigned:
                content.append(
                    cast(
                        BetaContentBlockParam,
                        {"type": "thinking", "thinking": current_thinking_content or ""},
                    )
                )
                current_thinking_content = None
            continue

        _flush_thinking()
        if isinstance(part, message.TextPart):
            content.append(cast(BetaTextBlockParam, {"type": "text", "text": part.text}))
        elif isinstance(part, message.ToolCallPart):
            if is_deepseek_model(model_name) and not has_native_thinking_text and not inserted_empty_deepseek_thinking:
                content.append(cast(BetaContentBlockParam, {"type": "thinking", "thinking": ""}))
                inserted_empty_deepseek_thinking = True
            _append_tool_use_block(part)

    _flush_thinking()

    return {"role": "assistant", "content": content}


def ephemeral_cache_control(ttl: Literal["5m", "1h"]) -> BetaCacheControlEphemeralParam:
    return {"type": "ephemeral", "ttl": "1h"} if ttl == "1h" else {"type": "ephemeral"}


def _add_cache_control(messages: list[BetaMessageParam], *, ttl: Literal["5m", "1h"]) -> None:
    # Identity and system blocks use the same TTL and occupy at most three slots.
    for msg in reversed(messages):
        for block in reversed(cast(list[_RequestBlock], msg["content"])):
            if block["type"] == "text" and not block["text"].strip():
                continue
            if (
                block["type"] == "text"
                or block["type"] == "image"
                or block["type"] == "tool_result"
                or block["type"] == "tool_use"
            ):
                block["cache_control"] = ephemeral_cache_control(ttl)
                return


def _image_blocks(
    messages: Iterable[BetaMessageParam],
) -> Iterator[tuple[list[_RequestBlock], int, BetaImageBlockParam]]:
    for msg in messages:
        contents = cast(list[_RequestBlock], msg["content"])
        for index, block in enumerate(contents):
            if block["type"] == "image":
                yield contents, index, block
            elif block["type"] == "tool_result":
                nested = cast(list[_RequestBlock], block["content"])
                for nested_index, child in enumerate(nested):
                    if child["type"] == "image":
                        yield nested, nested_index, child


def _image_omission(image: BetaImageBlockParam, reason: str) -> BetaTextBlockParam:
    placeholder: BetaTextBlockParam = {"type": "text", "text": f"[image omitted from request: {reason}]"}
    if "cache_control" in image:
        placeholder["cache_control"] = image["cache_control"]
    return placeholder


def request_image_hashes(messages: Iterable[BetaMessageParam]) -> tuple[str, ...]:
    hashes: list[str] = []
    for _, _, image in _image_blocks(messages):
        source = cast(BetaBase64ImageSourceParam | BetaURLImageSourceParam, image["source"])
        if source["type"] == "base64":
            digest = hashlib.sha256(source["media_type"].encode())
            digest.update(cast(str, source["data"]).encode())
        else:
            digest = hashlib.sha256(source["url"].encode())
        hashes.append(digest.hexdigest())
    return tuple(hashes)


def enforce_request_byte_limit(
    body: dict[str, object],
    messages: list[BetaMessageParam],
    *,
    single_image_dimensions: bool = False,
) -> bool:
    """Trim inline images and report whether the request left the many-image range."""
    size = request_json_size_bytes(body)
    if size <= _REQUEST_BYTE_LIMIT and not single_image_dimensions:
        return False

    images = list(_image_blocks(messages))
    remaining = len(images)
    image_target = ANTHROPIC_MANY_IMAGE_THRESHOLD if single_image_dimensions else _MAX_REQUEST_IMAGES
    for contents, index, image in images:
        if size <= _REQUEST_TRIM_TARGET_BYTES and remaining <= image_target:
            break
        if image["source"]["type"] != "base64":
            continue
        placeholder = _image_omission(image, "request size limit")
        size -= request_json_size_bytes(image) - request_json_size_bytes(placeholder)
        contents[index] = placeholder
        remaining -= 1

    if size > _REQUEST_BYTE_LIMIT:
        raise AnthropicRequestTooLargeError(
            f"Anthropic request is {size:,} UTF-8 JSON bytes after removing inline images "
            f"(limit {_REQUEST_BYTE_LIMIT:,} bytes). Shorten the input or compact the conversation and try again."
        )
    return remaining <= ANTHROPIC_MANY_IMAGE_THRESHOLD < len(images)


def convert_history_to_input(
    history: list[message.Message],
    model_name: str | None,
    *,
    cache_ttl: Literal["5m", "1h"] | None = "5m",
    inline_payload_budget_bytes: int | None = None,
    single_image_dimensions: bool = False,
) -> list[BetaMessageParam]:
    """Convert a list of messages to beta message params."""
    attached = attach_developer_messages(history)
    max_dim = MAX_IMAGE_DIMENSION
    if not single_image_dimensions and count_images(attached) > ANTHROPIC_MANY_IMAGE_THRESHOLD:
        max_dim = ANTHROPIC_MANY_IMAGE_DIMENSION
    prepared = apply_inline_image_budget(
        attached, max_dimension=max_dim, inline_payload_budget_bytes=inline_payload_budget_bytes
    )
    if max_dim != MAX_IMAGE_DIMENSION and count_images(prepared) <= ANTHROPIC_MANY_IMAGE_THRESHOLD:
        max_dim = MAX_IMAGE_DIMENSION
        prepared = apply_inline_image_budget(
            attached, max_dimension=max_dim, inline_payload_budget_bytes=inline_payload_budget_bytes
        )

    messages: list[BetaMessageParam] = []
    pending_tool_blocks: list[BetaToolResultBlockParam] = []

    def flush_tool_blocks() -> None:
        nonlocal pending_tool_blocks
        if pending_tool_blocks:
            messages.append(_tool_blocks_to_message(pending_tool_blocks))
            pending_tool_blocks = []

    for msg, attachment in prepared:
        match msg:
            case message.ToolResultMessage():
                pending_tool_blocks.append(_tool_message_to_block(msg, attachment, max_dimension=max_dim))
            case message.UserMessage():
                flush_tool_blocks()
                messages.append(_user_message_to_message(msg, attachment, max_dimension=max_dim))
            case message.AssistantMessage():
                flush_tool_blocks()
                messages.append(_assistant_message_to_message(msg, model_name))
            case message.SystemMessage():
                continue
            case _:
                continue

    flush_tool_blocks()
    if cache_ttl is not None:
        _add_cache_control(messages, ttl=cache_ttl)
    images = list(_image_blocks(messages))
    for contents, index, image in images[: max(0, len(images) - _MAX_REQUEST_IMAGES)]:
        contents[index] = _image_omission(image, "image count limit")
    return messages


def convert_system_to_input(
    system: str | None,
    system_messages: list[message.SystemMessage] | None = None,
    *,
    cache_ttl: Literal["5m", "1h"] | None = "5m",
) -> list[BetaTextBlockParam]:
    blocks: list[BetaTextBlockParam] = [
        {"type": "text", "text": text} for text in split_system_prompt_for_cache(system) if text and text.strip()
    ]
    if cache_ttl is not None:
        for block in blocks:
            block["cache_control"] = ephemeral_cache_control(cache_ttl)
    has_explicit_cache_block = bool(blocks)

    if system_messages:
        for msg in system_messages:
            system_text = "\n".join(part.text for part in msg.parts)
            if system_text.strip():
                blocks.append({"type": "text", "text": system_text})

    if cache_ttl is not None and blocks and not has_explicit_cache_block:
        blocks[-1]["cache_control"] = ephemeral_cache_control(cache_ttl)
    return blocks


def convert_tool_schema(
    tools: list[llm_param.ToolSchema] | None,
    model_name: str | None,
) -> list[BetaToolParam]:
    if tools is None:
        return []
    enable_eager_input_streaming = model_supports_eager_input_streaming(model_name)
    return [
        cast(
            BetaToolParam,
            {
                "input_schema": canonicalize_json(tool.parameters),
                "name": tool.name,
                "description": tool.description,
                **({"eager_input_streaming": True} if enable_eager_input_streaming else {}),
            },
        )
        for tool in tools
    ]
