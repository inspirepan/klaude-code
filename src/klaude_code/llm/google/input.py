# pyright: reportReturnType=false
# pyright: reportArgumentType=false
# pyright: reportUnknownMemberType=false
# pyright: reportAttributeAccessIssue=false

import json
from base64 import b64decode
from binascii import Error as BinasciiError
from typing import Any, cast

from google.genai import types

from klaude_code.llm.image import MAX_IMAGE_DIMENSION, image_file_to_data_url, image_url_to_request_url, parse_data_url
from klaude_code.llm.input_common import (
    DeveloperAttachment,
    ImagePart,
    apply_inline_image_budget,
    attach_developer_messages,
    merge_attachment_text,
    split_thinking_parts,
)
from klaude_code.llm.json_stable import canonicalize_json
from klaude_code.prompts.messages import EMPTY_TOOL_OUTPUT_MESSAGE
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import is_gemini3_plus_model


def _data_url_to_blob(url: str) -> types.Blob:
    media_type, _, decoded = parse_data_url(url)
    return types.Blob(data=decoded, mime_type=media_type)


def _image_part_to_part(image: ImagePart) -> types.Part | None:
    url = image_file_to_data_url(image) if isinstance(image, message.ImageFilePart) else image_url_to_request_url(image)
    if url is None:
        return None
    if url.startswith("data:"):
        return types.Part(inline_data=_data_url_to_blob(url))
    # Best-effort: Gemini supports file URIs, and may accept public HTTPS URLs.
    return types.Part(file_data=types.FileData(file_uri=url))


def _image_part_to_function_response_part(image: ImagePart) -> types.FunctionResponsePart | None:
    url = image_file_to_data_url(image) if isinstance(image, message.ImageFilePart) else image_url_to_request_url(image)
    if url is None:
        return None
    if url.startswith("data:"):
        media_type, _, decoded = parse_data_url(url)
        return types.FunctionResponsePart.from_bytes(data=decoded, mime_type=media_type)
    return types.FunctionResponsePart.from_uri(file_uri=url)


def _user_message_to_content(msg: message.UserMessage, attachment: DeveloperAttachment) -> types.Content:
    parts: list[types.Part] = []
    if attachment.prefix_text:
        parts.append(types.Part(text=attachment.prefix_text))
    for part in msg.parts:
        if isinstance(part, message.TextPart):
            parts.append(types.Part(text=part.text))
        elif isinstance(part, (message.ImageURLPart, message.ImageFilePart)):
            img_part = _image_part_to_part(part)
            if img_part is not None:
                parts.append(img_part)
    if attachment.text:
        parts.append(types.Part(text=attachment.text))
    for image in attachment.images:
        if (img_part := _image_part_to_part(image)) is not None:
            parts.append(img_part)
    if not parts:
        parts.append(types.Part(text=""))
    return types.Content(role="user", parts=parts)


def _tool_messages_to_contents(
    msgs: list[tuple[message.ToolResultMessage, DeveloperAttachment]], model_name: str | None
) -> list[types.Content]:
    supports_multimodal_function_response = is_gemini3_plus_model(model_name)

    response_parts: list[types.Part] = []
    extra_image_contents: list[types.Content] = []

    for msg, attachment in msgs:
        merged_text = merge_attachment_text(
            msg.output_text or EMPTY_TOOL_OUTPUT_MESSAGE,
            attachment.text,
            prefix_text=attachment.prefix_text,
        )
        has_text = merged_text.strip() != ""

        images: list[ImagePart] = [
            part for part in msg.parts if isinstance(part, (message.ImageURLPart, message.ImageFilePart))
        ]
        images.extend(attachment.images)
        image_parts: list[types.Part] = []
        function_response_parts: list[types.FunctionResponsePart] = []

        for image in images:
            try:
                img_part = _image_part_to_part(image)
                fn_part = _image_part_to_function_response_part(image)
                if img_part is not None and fn_part is not None:
                    image_parts.append(img_part)
                    function_response_parts.append(fn_part)
            except ValueError:
                continue

        has_images = len(image_parts) > 0
        response_value = merged_text if has_text else "(see attached image)" if has_images else ""
        response_payload = {"error": response_value} if msg.status != "success" else {"output": response_value}

        function_response = types.FunctionResponse(
            name=msg.tool_name,
            response=response_payload,
            parts=function_response_parts if (has_images and supports_multimodal_function_response) else None,
        )
        response_parts.append(types.Part(function_response=function_response))

        if has_images and not supports_multimodal_function_response:
            extra_image_contents.append(
                types.Content(role="user", parts=[types.Part(text="Tool result image:"), *image_parts])
            )

    contents: list[types.Content] = []
    if response_parts:
        contents.append(types.Content(role="user", parts=response_parts))
    contents.extend(extra_image_contents)
    return contents


def _decode_thought_signature(sig: str | None) -> bytes | None:
    """Decode base64 thought signature to bytes."""
    if not sig:
        return None
    try:
        return b64decode(sig)
    except (BinasciiError, ValueError):
        return None


def _assistant_message_to_content(msg: message.AssistantMessage, model_name: str | None) -> types.Content | None:
    parts: list[types.Part] = []
    native_thinking_parts, degraded_thinking_texts = split_thinking_parts(
        msg, model_name, include_standalone_signatures=True
    )
    native_thinking_ids = {id(part) for part in native_thinking_parts}

    for part in msg.parts:
        if isinstance(part, message.ThinkingTextPart):
            if id(part) not in native_thinking_ids:
                continue
            parts.append(types.Part(text=part.text, thought=True))

        elif isinstance(part, message.ThinkingSignaturePart):
            if id(part) not in native_thinking_ids:
                continue
            if part.format != "google":
                continue
            sig_bytes = _decode_thought_signature(part.signature)
            if not sig_bytes:
                continue
            if part.standalone:
                parts.append(types.Part(text="", thought_signature=sig_bytes))
            elif parts:
                last_part = parts[-1]
                parts[-1] = types.Part(
                    text=last_part.text,
                    thought=last_part.thought,
                    function_call=last_part.function_call,
                    inline_data=last_part.inline_data,
                    file_data=last_part.file_data,
                    thought_signature=sig_bytes,
                )

        elif isinstance(part, message.TextPart):
            parts.append(types.Part(text=part.text))

        elif isinstance(part, message.ToolCallPart):
            args: dict[str, Any]
            if part.arguments_json:
                try:
                    loaded: object = json.loads(part.arguments_json)
                except json.JSONDecodeError:
                    loaded = {"_raw": part.arguments_json}
            else:
                loaded = {}

            canonical = canonicalize_json(loaded)
            args = cast(dict[str, Any], canonical) if isinstance(canonical, dict) else {"_value": canonical}
            parts.append(
                types.Part(
                    function_call=types.FunctionCall(name=part.tool_name, args=args),
                )
            )

    if degraded_thinking_texts:
        parts.insert(0, types.Part(text="<thinking>\n" + "\n".join(degraded_thinking_texts) + "\n</thinking>"))

    if not parts:
        return None
    return types.Content(role="model", parts=parts)


def convert_history_to_contents(
    history: list[message.Message],
    model_name: str | None,
) -> list[types.Content]:
    contents: list[types.Content] = []
    pending_tool_messages: list[tuple[message.ToolResultMessage, DeveloperAttachment]] = []

    def flush_tool_messages() -> None:
        nonlocal pending_tool_messages
        if pending_tool_messages:
            contents.extend(_tool_messages_to_contents(pending_tool_messages, model_name=model_name))
            pending_tool_messages = []

    attached = apply_inline_image_budget(attach_developer_messages(history), max_dimension=MAX_IMAGE_DIMENSION)
    for msg, attachment in attached:
        match msg:
            case message.ToolResultMessage():
                pending_tool_messages.append((msg, attachment))
            case message.UserMessage():
                flush_tool_messages()
                contents.append(_user_message_to_content(msg, attachment))
            case message.AssistantMessage():
                flush_tool_messages()
                content = _assistant_message_to_content(msg, model_name=model_name)
                if content is not None:
                    contents.append(content)
            case message.SystemMessage():
                continue
            case _:
                continue

    flush_tool_messages()
    return contents


def convert_tool_schema(tools: list[llm_param.ToolSchema] | None) -> list[types.Tool]:
    if tools is None or len(tools) == 0:
        return []
    declarations = [
        types.FunctionDeclaration(
            name=tool.name,
            description=tool.description,
            parameters_json_schema=canonicalize_json(tool.parameters),
        )
        for tool in tools
    ]
    return [types.Tool(function_declarations=declarations)]
