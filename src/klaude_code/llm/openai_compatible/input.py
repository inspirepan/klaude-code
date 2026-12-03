# pyright: reportReturnType=false
# pyright: reportArgumentType=false
# pyright: reportUnknownMemberType=false
# pyright: reportAttributeAccessIssue=false

from typing import cast

from openai.types import chat

from klaude_code.llm.image import MAX_IMAGE_DIMENSION
from klaude_code.llm.input_common import (
    apply_inline_image_budget,
    attach_developer_messages,
    build_assistant_common_fields,
    build_chat_content_parts,
    build_tool_message_for_chat_completions,
    collect_text_content,
)
from klaude_code.llm.json_stable import canonicalize_json
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.system_prompt import strip_system_prompt_boundary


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
