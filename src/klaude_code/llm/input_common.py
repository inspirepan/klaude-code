"""Common utilities for converting message history to LLM input formats."""

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from klaude_code.protocol.llm_param import LLMCallParameter, LLMConfigParameter

from klaude_code.const import DEFAULT_MAX_TOKENS
from klaude_code.llm.image import (
    InlineRequestImage,
    image_file_to_data_url,
    image_url_to_request_url,
    prepare_request_image,
)
from klaude_code.prompts.messages import EMPTY_TOOL_OUTPUT_MESSAGE
from klaude_code.protocol import message

ImagePart = message.ImageURLPart | message.ImageFilePart
INLINE_IMAGE_PAYLOAD_BUDGET_BYTES = 8 * 1024 * 1024
_REQUEST_JSON_ENCODER = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def request_json_size_bytes(body: object) -> int:
    """Measure the compact UTF-8 JSON body without allocating a copy of the whole request."""
    return sum(
        len(chunk) if chunk.isascii() else len(chunk.encode("utf-8"))
        for chunk in _REQUEST_JSON_ENCODER.iterencode(body)
    )


def _empty_image_parts() -> list[ImagePart]:
    return []


@dataclass
class DeveloperAttachment:
    prefix_text: str = ""
    text: str = ""
    images: list[ImagePart] = field(default_factory=_empty_image_parts)


@dataclass
class _ImageOccurrence:
    tuple_index: int
    source: Literal["message", "attachment"]
    part_index: int
    image: ImagePart
    prepared: InlineRequestImage | str | None = None
    unavailable: bool = False


def count_images(messages: list[tuple[message.Message, DeveloperAttachment]]) -> int:
    count = 0
    for msg, attachment in messages:
        if isinstance(msg, (message.UserMessage, message.ToolResultMessage)):
            count += sum(1 for p in msg.parts if isinstance(p, (message.ImageURLPart, message.ImageFilePart)))
        count += len(attachment.images)
    return count


def _image_placeholder(image: ImagePart, prepared: InlineRequestImage | str | None) -> str:
    source = image.source_file_path if isinstance(image, message.ImageURLPart) else image.file_path
    source_text = f" source={source}" if source else ""
    if isinstance(prepared, InlineRequestImage):
        size_bytes = len(prepared.url.encode("utf-8")) if not prepared.url.isascii() else len(prepared.url)
    elif prepared is not None:
        size_bytes = len(prepared.encode("utf-8"))
    elif isinstance(image, message.ImageFilePart) and image.byte_size is not None:
        size_bytes = ((image.byte_size + 2) // 3) * 4
    elif isinstance(image, message.ImageURLPart):
        size_bytes = len(image.url.encode("utf-8"))
    else:
        size_bytes = 0
    size_kb = size_bytes / 1024
    if isinstance(prepared, InlineRequestImage) and not prepared.within_size_limits:
        reason = "single image size limit exceeded"
    else:
        reason = "inline image payload budget exceeded"
    return f"[image omitted from request: {reason};{source_text} size={size_kb:.1f}KB]"


def missing_image_placeholder(image: ImagePart) -> str:
    source = image.source_file_path if isinstance(image, message.ImageURLPart) else image.file_path
    source_text = f" source={source}" if source else ""
    return f"[image unavailable: image data could not be read or decoded;{source_text}]"


def vision_unsupported_placeholder(image: ImagePart) -> str:
    source = image.source_file_path if isinstance(image, message.ImageURLPart) else image.file_path
    if source is None and isinstance(image, message.ImageURLPart) and not image.url.startswith("data:"):
        source = image.url
    source_text = f" path={source}" if source else ""
    return (
        f"[image not sent: current model does not support image input;{source_text}. Use the LookAt tool to view it.]"
    )


def strip_images_for_text_only_model(messages: list[message.Message]) -> list[message.Message]:
    """Replace image parts with text placeholders for models without vision.

    Returns copies of affected messages; history message objects are shared
    across requests and must never be mutated in place.
    """
    result: list[message.Message] = []
    for msg in messages:
        if not isinstance(msg, (message.UserMessage, message.DeveloperMessage, message.ToolResultMessage)):
            result.append(msg)
            continue
        image_parts = [p for p in msg.parts if isinstance(p, (message.ImageURLPart, message.ImageFilePart))]
        if not image_parts:
            result.append(msg)
            continue
        if isinstance(msg, message.ToolResultMessage):
            # ToolResultMessage.parts must not include text parts; append
            # placeholders to output_text instead.
            new_parts = [p for p in msg.parts if not isinstance(p, (message.ImageURLPart, message.ImageFilePart))]
            suffix = "\n".join(vision_unsupported_placeholder(part) for part in image_parts)
            output_text = msg.output_text or EMPTY_TOOL_OUTPUT_MESSAGE
            result.append(
                msg.model_copy(
                    update={
                        "parts": new_parts,
                        "output_text": f"{output_text}\n{suffix}" if output_text else suffix,
                    }
                )
            )
        else:
            new_parts = [
                message.TextPart(text=vision_unsupported_placeholder(part))
                if isinstance(part, (message.ImageURLPart, message.ImageFilePart))
                else part
                for part in msg.parts
            ]
            result.append(msg.model_copy(update={"parts": new_parts}))
    return result


def _frozen_url_part(
    image: ImagePart, prepared: InlineRequestImage | str, inline_images: dict[int, InlineRequestImage] | None
) -> message.ImageURLPart:
    part = message.ImageURLPart(
        url=prepared.url if isinstance(prepared, InlineRequestImage) else prepared,
        id=image.id if isinstance(image, message.ImageURLPart) else None,
        frozen=True,
        source_file_path=image.source_file_path if isinstance(image, message.ImageURLPart) else image.file_path,
    )
    if inline_images is not None and isinstance(prepared, InlineRequestImage):
        inline_images[id(part)] = prepared
    return part


def _collect_image_occurrences(
    attached: list[tuple[message.Message, DeveloperAttachment]],
) -> list[_ImageOccurrence]:
    occurrences: list[_ImageOccurrence] = []
    for tuple_index, (msg, attachment) in enumerate(attached):
        if isinstance(msg, (message.UserMessage, message.ToolResultMessage)):
            for part_index, part in enumerate(msg.parts):
                if isinstance(part, (message.ImageURLPart, message.ImageFilePart)):
                    occurrences.append(_ImageOccurrence(tuple_index, "message", part_index, part))
        for part_index, image in enumerate(attachment.images):
            occurrences.append(_ImageOccurrence(tuple_index, "attachment", part_index, image))
    return occurrences


def _kept_image_occurrences(
    occurrences: list[_ImageOccurrence],
    *,
    max_dimension: int,
    inline_payload_budget_bytes: int,
) -> set[tuple[int, str, int]]:
    if not occurrences:
        return set()
    from PIL.Image import DecompressionBombError

    kept: set[tuple[int, str, int]] = set()
    inline_bytes = 0
    inline_cutoff_reached = False
    for occurrence in reversed(occurrences):
        key = (occurrence.tuple_index, occurrence.source, occurrence.part_index)
        image = occurrence.image
        if inline_cutoff_reached and not (
            isinstance(image, message.ImageURLPart) and not image.url.startswith("data:")
        ):
            continue

        try:
            prepared = prepare_request_image(image, max_dimension=max_dimension)
        except (OSError, ValueError, SyntaxError, EOFError, DecompressionBombError):
            occurrence.unavailable = True
            continue
        occurrence.prepared = prepared
        if isinstance(prepared, str):
            kept.add(key)
            continue
        if not prepared.within_size_limits:
            continue
        size = len(prepared.url) if prepared.url.isascii() else len(prepared.url.encode("utf-8"))
        if inline_bytes + size <= inline_payload_budget_bytes:
            inline_bytes += size
            kept.add(key)
        else:
            inline_cutoff_reached = True
    return kept


def apply_inline_image_budget(
    attached: list[tuple[message.Message, DeveloperAttachment]],
    *,
    max_dimension: int,
    inline_payload_budget_bytes: int | None = None,
    inline_images: dict[int, InlineRequestImage] | None = None,
) -> list[tuple[message.Message, DeveloperAttachment]]:
    if count_images(attached) == 0:
        return attached

    occurrences = _collect_image_occurrences(attached)
    occurrence_by_key = {
        (occurrence.tuple_index, occurrence.source, occurrence.part_index): occurrence for occurrence in occurrences
    }
    kept = _kept_image_occurrences(
        occurrences,
        max_dimension=max_dimension,
        inline_payload_budget_bytes=(
            INLINE_IMAGE_PAYLOAD_BUDGET_BYTES if inline_payload_budget_bytes is None else inline_payload_budget_bytes
        ),
    )

    result: list[tuple[message.Message, DeveloperAttachment]] = []
    for tuple_index, (msg, attachment) in enumerate(attached):
        new_msg = msg
        if isinstance(msg, (message.UserMessage, message.ToolResultMessage)):
            new_parts: list[message.Part] = []
            omitted_message_text: list[str] = []
            changed = False
            for part_index, part in enumerate(msg.parts):
                if not isinstance(part, (message.ImageURLPart, message.ImageFilePart)):
                    new_parts.append(part)
                    continue
                key = (tuple_index, "message", part_index)
                occurrence = occurrence_by_key.get(key)
                changed = True
                if occurrence is None or occurrence.unavailable:
                    placeholder = missing_image_placeholder(part)
                elif key in kept:
                    assert occurrence.prepared is not None
                    new_parts.append(_frozen_url_part(part, occurrence.prepared, inline_images))
                    continue
                else:
                    placeholder = _image_placeholder(part, occurrence.prepared)
                if isinstance(msg, message.ToolResultMessage):
                    omitted_message_text.append(placeholder)
                else:
                    new_parts.append(message.TextPart(text=placeholder))
            if changed:
                update: dict[str, object] = {"parts": new_parts}
                if omitted_message_text and isinstance(msg, message.ToolResultMessage):
                    suffix = "\n".join(omitted_message_text)
                    output_text = msg.output_text or EMPTY_TOOL_OUTPUT_MESSAGE
                    update["output_text"] = f"{output_text}\n{suffix}" if output_text else suffix
                new_msg = msg.model_copy(update=update)

        attachment_images: list[ImagePart] = []
        omitted_attachment_text: list[str] = []
        attachment_changed = False
        for part_index, image in enumerate(attachment.images):
            key = (tuple_index, "attachment", part_index)
            occurrence = occurrence_by_key.get(key)
            attachment_changed = True
            if occurrence is None or occurrence.unavailable:
                omitted_attachment_text.append(missing_image_placeholder(image))
            elif key in kept:
                assert occurrence.prepared is not None
                attachment_images.append(_frozen_url_part(image, occurrence.prepared, inline_images))
            else:
                omitted_attachment_text.append(_image_placeholder(image, occurrence.prepared))
        if attachment_changed:
            attachment_text = attachment.text
            if omitted_attachment_text:
                suffix = "\n".join(omitted_attachment_text)
                attachment_text = f"{attachment_text}\n{suffix}" if attachment_text else suffix
            attachment = DeveloperAttachment(
                prefix_text=attachment.prefix_text,
                text=attachment_text,
                images=attachment_images,
            )

        result.append((new_msg, attachment))
    return result


def _extract_developer_content(msg: message.DeveloperMessage) -> tuple[str, list[ImagePart]]:
    text_parts: list[str] = []
    images: list[ImagePart] = []
    for part in msg.parts:
        if isinstance(part, message.TextPart):
            text_parts.append(part.text + "\n")
        elif isinstance(part, (message.ImageURLPart, message.ImageFilePart)):
            images.append(part)
    return "".join(text_parts), images


def attach_developer_messages(
    messages: Iterable[message.Message],
) -> list[tuple[message.Message, DeveloperAttachment]]:
    """Attach developer content to user/tool messages within the current turn."""
    message_list = list(messages)
    attachments = [DeveloperAttachment() for _ in message_list]
    last_user_tool_idx: int | None = None
    after_assistant = False

    for idx, msg in enumerate(message_list):
        if isinstance(msg, message.AssistantMessage):
            last_user_tool_idx = None
            after_assistant = True
            continue
        if isinstance(msg, (message.UserMessage, message.ToolResultMessage)):
            last_user_tool_idx = idx
            continue
        if isinstance(msg, message.DeveloperMessage):
            dev_text, dev_images = _extract_developer_content(msg)
            if not dev_text and not dev_images:
                continue
            if last_user_tool_idx is None:
                if not after_assistant:
                    continue
                next_index = next(
                    (
                        index
                        for index in range(idx + 1, len(message_list))
                        if not isinstance(message_list[index], message.DeveloperMessage)
                    ),
                    None,
                )
                if next_index is None or not isinstance(message_list[next_index], message.ToolResultMessage):
                    # Keep new content beyond the previous turn's cache boundary.
                    message_list[idx] = message.UserMessage(parts=msg.parts)
                    last_user_tool_idx = idx
                    continue
                # Tool results must immediately follow the assistant tool calls.
                last_user_tool_idx = next_index
            attachment = attachments[last_user_tool_idx]
            if msg.attachment_position == "prepend":
                attachment.prefix_text += dev_text
            else:
                attachment.text += dev_text
            attachment.images.extend(dev_images)

    result: list[tuple[message.Message, DeveloperAttachment]] = []
    for idx, msg in enumerate(message_list):
        if isinstance(msg, message.DeveloperMessage):
            continue
        result.append((msg, attachments[idx]))

    return result


def merge_attachment_text(tool_output: str | None, attachment_text: str, *, prefix_text: str = "") -> str:
    """Merge tool output with attachment text."""
    base = tool_output or ""
    if prefix_text:
        base = f"{prefix_text}\n{base}" if base else prefix_text
    if attachment_text:
        base = f"{base}\n{attachment_text}" if base else attachment_text
    return base


def collect_text_content(parts: list[message.Part]) -> str:
    return "".join(part.text for part in parts if isinstance(part, message.TextPart))


def build_chat_content_parts(
    msg: message.UserMessage,
    attachment: DeveloperAttachment,
) -> list[dict[str, object]]:
    parts: list[dict[str, object]] = []
    if attachment.prefix_text:
        parts.append({"type": "text", "text": attachment.prefix_text})
    for part in msg.parts:
        if isinstance(part, message.TextPart):
            parts.append({"type": "text", "text": part.text})
        elif isinstance(part, message.ImageURLPart):
            parts.append({"type": "image_url", "image_url": {"url": image_url_to_request_url(part)}})
        elif isinstance(part, message.ImageFilePart):
            url = image_file_to_data_url(part)
            if url is not None:
                parts.append({"type": "image_url", "image_url": {"url": url}})
    if attachment.text:
        parts.append({"type": "text", "text": attachment.text})
    for image in attachment.images:
        if isinstance(image, message.ImageFilePart):
            url = image_file_to_data_url(image)
            if url is not None:
                parts.append({"type": "image_url", "image_url": {"url": url}})
        elif isinstance(image, message.ImageURLPart):
            parts.append({"type": "image_url", "image_url": {"url": image_url_to_request_url(image)}})
    if not parts:
        parts.append({"type": "text", "text": ""})
    return parts


def build_tool_message_for_chat_completions(
    msg: message.ToolResultMessage,
    attachment: DeveloperAttachment,
) -> tuple[dict[str, object], dict[str, object] | None]:
    """Build tool message for OpenAI Chat Completions API.

    OpenAI Chat Completions API does not support image_url in tool messages.
    Images are extracted and returned as a separate user message to be appended after the tool message.

    Returns:
        A tuple of (tool_message, optional_user_message_with_images).
        The user_message is None if there are no images.
    """
    merged_text = merge_attachment_text(
        msg.output_text or EMPTY_TOOL_OUTPUT_MESSAGE,
        attachment.text,
        prefix_text=attachment.prefix_text,
    )

    # Collect all images
    image_urls: list[dict[str, object]] = []
    for part in msg.parts:
        if isinstance(part, message.ImageFilePart):
            if (url := image_file_to_data_url(part)) is not None:
                image_urls.append({"type": "image_url", "image_url": {"url": url}})
        elif isinstance(part, message.ImageURLPart):
            image_urls.append({"type": "image_url", "image_url": {"url": image_url_to_request_url(part)}})
    for image in attachment.images:
        if isinstance(image, message.ImageFilePart):
            if (url := image_file_to_data_url(image)) is not None:
                image_urls.append({"type": "image_url", "image_url": {"url": url}})
        else:
            image_urls.append({"type": "image_url", "image_url": {"url": image_url_to_request_url(image)}})

    tool_message: dict[str, object] = {
        "role": "tool",
        "content": merged_text,
        "tool_call_id": msg.call_id,
    }

    # Build user message with images if any
    user_message: dict[str, object] | None = None
    if image_urls:
        user_message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "Attached image(s) from tool result:"},
                *image_urls,
            ],
        }

    return tool_message, user_message


def build_assistant_common_fields(msg: message.AssistantMessage) -> dict[str, object]:
    result: dict[str, object] = {}

    tool_calls = [part for part in msg.parts if isinstance(part, message.ToolCallPart)]
    if tool_calls:
        result["tool_calls"] = [
            {
                "id": tc.call_id,
                "type": "function",
                "function": {
                    "name": tc.tool_name,
                    "arguments": tc.arguments_json,
                },
            }
            for tc in tool_calls
        ]

    thinking_parts = [part for part in msg.parts if isinstance(part, message.ThinkingTextPart)]
    if thinking_parts:
        reasoning_field = next((p.reasoning_field for p in thinking_parts if p.reasoning_field), None)
        if reasoning_field == "reasoning_details":
            # Rebuild structured reasoning_details array (MiniMax M2.5 etc.)
            details: list[dict[str, object]] = []
            for part in msg.parts:
                if isinstance(part, message.ThinkingTextPart):
                    detail: dict[str, object] = {
                        "type": "reasoning.text",
                        "text": part.text,
                        "index": len(details),
                    }
                    if part.id:
                        detail["id"] = part.id
                    if part.format:
                        detail["format"] = part.format
                    details.append(detail)
                elif isinstance(part, message.ThinkingSignaturePart) and part.signature:
                    details.append(
                        {
                            "type": "reasoning.encrypted",
                            "data": part.signature,
                            "format": part.format,
                            "index": len(details),
                        }
                    )
            if details:
                result["reasoning_details"] = details
        else:
            thinking_text = "".join(part.text for part in thinking_parts)
            if thinking_text and reasoning_field:
                result[reasoning_field] = thinking_text

    return result


def split_thinking_parts(
    msg: message.AssistantMessage,
    model_name: str | None,
    *,
    include_standalone_signatures: bool = False,
) -> tuple[list[message.ThinkingTextPart | message.ThinkingSignaturePart], list[str]]:
    native_parts: list[message.ThinkingTextPart | message.ThinkingSignaturePart] = []
    degraded_texts: list[str] = []
    for part in msg.parts:
        if isinstance(part, message.ThinkingTextPart):
            if part.model_id and model_name and part.model_id != model_name:
                degraded_texts.append(part.text)
                continue
            native_parts.append(part)
        elif isinstance(part, message.ThinkingSignaturePart):
            if part.standalone and not include_standalone_signatures:
                continue
            if part.model_id and model_name and part.model_id != model_name:
                continue
            native_parts.append(part)
    return native_parts, degraded_texts


def apply_config_defaults(param: "LLMCallParameter", config: "LLMConfigParameter") -> "LLMCallParameter":
    """Apply config defaults to LLM call parameters."""
    if param.model_id is None:
        param.model_id = config.model_id
    if param.temperature is None:
        param.temperature = config.temperature
    if param.max_tokens is None:
        param.max_tokens = config.max_tokens
    if param.max_tokens is None:
        param.max_tokens = DEFAULT_MAX_TOKENS
    if param.context_limit is None:
        param.context_limit = config.context_limit
    if param.effort is None:
        param.effort = config.effort
    if param.verbosity is None:
        param.verbosity = config.verbosity
    if param.thinking is None:
        param.thinking = config.thinking
    if param.provider_routing is None:
        param.provider_routing = config.provider_routing
    if not param.fast_mode:
        param.fast_mode = config.fast_mode
    if param.service_tier is None:
        param.service_tier = config.service_tier
    if param.speed is None:
        param.speed = config.speed
    if param.cache_retention is None:
        param.cache_retention = config.cache_retention
    if param.supports_vision:
        param.supports_vision = config.supports_vision
    if not param.supports_vision:
        param.input = strip_images_for_text_only_model(param.input)
    return param
