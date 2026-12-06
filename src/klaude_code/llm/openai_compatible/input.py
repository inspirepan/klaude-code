# pyright: reportReturnType=false
# pyright: reportArgumentType=false
# pyright: reportUnknownMemberType=false
# pyright: reportAttributeAccessIssue=false

from typing import cast

from openai.types import chat

from klaude_code.llm.image import MAX_IMAGE_DIMENSION, image_file_to_data_url, image_url_to_request_url
from klaude_code.llm.input_common import (
    EMPTY_TOOL_OUTPUT_MESSAGE,
    DeveloperAttachment,
    apply_inline_image_budget,
    attach_developer_messages,
    collect_text_content,
    merge_attachment_text,
)
from klaude_code.llm.json_stable import canonicalize_json
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.system_prompt import strip_system_prompt_boundary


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

    Images are extracted into a follow-up user message because Chat Completions
    tool messages do not accept ``image_url`` blocks.
    """
    merged_text = merge_attachment_text(
        msg.output_text or EMPTY_TOOL_OUTPUT_MESSAGE,
        attachment.text,
        prefix_text=attachment.prefix_text,
    )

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


def build_assistant_common_fields(
    msg: message.AssistantMessage, *, include_reasoning: bool = True
) -> dict[str, object]:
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

    if not include_reasoning:
        return result

    thinking_parts = [part for part in msg.parts if isinstance(part, message.ThinkingTextPart)]
    if thinking_parts:
        reasoning_field = next((p.reasoning_field for p in thinking_parts if p.reasoning_field), None)
        if reasoning_field == "reasoning_details":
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


def _assistant_message_to_openai(msg: message.AssistantMessage) -> chat.ChatCompletionMessageParam:
    assistant_message: dict[str, object] = {"role": "assistant"}

    text_content = collect_text_content(msg.parts)
    if text_content:
        assistant_message["content"] = text_content

    assistant_message.update(build_assistant_common_fields(msg))
    return cast(chat.ChatCompletionMessageParam, assistant_message)


def convert_history_to_input(
    history: list[message.Message],
    system: str | None = None,
    model_name: str | None = None,
) -> list[chat.ChatCompletionMessageParam]:
    """Convert a list of messages to chat completion params."""
    is_deepseek = bool(model_name and model_name.lower().rsplit("/", 1)[-1].startswith("deepseek"))
    system = strip_system_prompt_boundary(system)
    messages: list[chat.ChatCompletionMessageParam] = (
        [cast(chat.ChatCompletionMessageParam, {"role": "system", "content": system})] if system else []
    )

    attached = apply_inline_image_budget(attach_developer_messages(history), max_dimension=MAX_IMAGE_DIMENSION)

    # Image user messages extracted from tool results are held back until all
    # tool messages for the current assistant tool_calls block are emitted:
    # strict providers reject a user message interleaved between the tool
    # messages answering one tool_calls block.
    pending_image_messages: list[chat.ChatCompletionMessageParam] = []

    def flush_pending_image_messages() -> None:
        messages.extend(pending_image_messages)
        pending_image_messages.clear()

    for msg, attachment in attached:
        if not isinstance(msg, message.ToolResultMessage):
            flush_pending_image_messages()
        match msg:
            case message.SystemMessage():
                system_text = "\n".join(part.text for part in msg.parts)
                if system_text:
                    messages.append(cast(chat.ChatCompletionMessageParam, {"role": "system", "content": system_text}))
            case message.UserMessage():
                parts = build_chat_content_parts(msg, attachment)
                messages.append(cast(chat.ChatCompletionMessageParam, {"role": "user", "content": parts}))
            case message.ToolResultMessage():
                tool_msg, user_msg = build_tool_message_for_chat_completions(msg, attachment)
                messages.append(cast(chat.ChatCompletionMessageParam, tool_msg))
                if user_msg is not None:
                    pending_image_messages.append(cast(chat.ChatCompletionMessageParam, user_msg))
            case message.AssistantMessage():
                assistant_message = _assistant_message_to_openai(msg)
                # Strict providers reject empty or reasoning-only assistant turns.
                if assistant_message.get("content") or assistant_message.get("tool_calls"):
                    if is_deepseek:
                        # DeepSeek requires this field even when the response omitted reasoning.
                        cast(dict[str, object], assistant_message).setdefault("reasoning_content", "")
                    messages.append(assistant_message)
            case _:
                continue
    flush_pending_image_messages()

    return messages


def convert_tool_schema(
    tools: list[llm_param.ToolSchema] | None,
) -> list[chat.ChatCompletionToolParam]:
    if tools is None:
        return []
    return [
        cast(
            chat.ChatCompletionToolParam,
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": canonicalize_json(tool.parameters),
                },
            },
        )
        for tool in tools
    ]
