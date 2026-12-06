# pyright: reportReturnType=false
# pyright: reportArgumentType=false
# pyright: reportAssignmentType=false

from typing import Any, cast

from openai.types import responses

from klaude_code.llm.image import MAX_IMAGE_DIMENSION, image_file_to_data_url, image_url_to_request_url
from klaude_code.llm.input_common import (
    DeveloperAttachment,
    apply_inline_image_budget,
    attach_developer_messages,
    merge_attachment_text,
    split_thinking_parts,
)
from klaude_code.llm.json_stable import canonicalize_json
from klaude_code.prompts.messages import EMPTY_TOOL_OUTPUT_MESSAGE
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import resolve_openai_image_detail


def _image_to_url(image: message.ImageURLPart | message.ImageFilePart) -> str | None:
    if isinstance(image, message.ImageFilePart):
        return image_file_to_data_url(image)
    return image_url_to_request_url(image)


def _build_user_content_parts(
    user: message.UserMessage,
    attachment: DeveloperAttachment,
    *,
    image_detail: str = "auto",
) -> list[responses.ResponseInputContentParam]:
    parts: list[responses.ResponseInputContentParam] = []
    if attachment.prefix_text:
        parts.append(cast(responses.ResponseInputContentParam, {"type": "input_text", "text": attachment.prefix_text}))
    for part in user.parts:
        if isinstance(part, message.TextPart):
            parts.append(cast(responses.ResponseInputContentParam, {"type": "input_text", "text": part.text}))
        elif isinstance(part, (message.ImageURLPart, message.ImageFilePart)):
            url = _image_to_url(part)
            if url is not None:
                parts.append(
                    cast(
                        responses.ResponseInputContentParam,
                        {"type": "input_image", "detail": image_detail, "image_url": url},
                    )
                )
    if attachment.text:
        parts.append(cast(responses.ResponseInputContentParam, {"type": "input_text", "text": attachment.text}))
    for image in attachment.images:
        if (url := _image_to_url(image)) is not None:
            parts.append(
                cast(
                    responses.ResponseInputContentParam,
                    {"type": "input_image", "detail": image_detail, "image_url": url},
                )
            )
    if not parts:
        parts.append(cast(responses.ResponseInputContentParam, {"type": "input_text", "text": ""}))
    return parts


def _build_tool_result_item(
    tool: message.ToolResultMessage,
    attachment: DeveloperAttachment,
    *,
    function_call_output_string: bool = False,
    include_input_status: bool = False,
    image_detail: str = "auto",
    is_custom_call: bool = False,
) -> responses.ResponseInputItemParam:
    text_output = merge_attachment_text(
        tool.output_text or EMPTY_TOOL_OUTPUT_MESSAGE,
        attachment.text,
        prefix_text=attachment.prefix_text,
    )
    images: list[message.ImageURLPart | message.ImageFilePart] = [
        part for part in tool.parts if isinstance(part, (message.ImageURLPart, message.ImageFilePart))
    ]
    images.extend(attachment.images)

    item_type = "custom_tool_call_output" if is_custom_call else "function_call_output"
    item: dict[str, Any] = {"type": item_type, "call_id": tool.call_id}
    if function_call_output_string or (is_custom_call and not images):
        item["output"] = text_output
        if include_input_status and not is_custom_call:
            item["status"] = "completed"
        return cast(responses.ResponseInputItemParam, item)

    content_parts: list[responses.ResponseInputContentParam] = []
    if text_output:
        content_parts.append(cast(responses.ResponseInputContentParam, {"type": "input_text", "text": text_output}))
    for image in images:
        if (url := _image_to_url(image)) is not None:
            content_parts.append(
                cast(
                    responses.ResponseInputContentParam,
                    {"type": "input_image", "detail": image_detail, "image_url": url},
                )
            )
    item["output"] = content_parts
    return cast(responses.ResponseInputItemParam, item)


def convert_history_to_input(
    history: list[message.Message],
    model_name: str | None = None,
    *,
    function_call_output_string: bool = False,
    include_input_status: bool = False,
    enable_freeform: bool = False,
) -> responses.ResponseInputParam:
    """Convert messages to Responses API input.

    If ``function_call_output_string`` is True, tool results are encoded as string
    ``function_call_output.output`` instead of structured content arrays.

    If ``include_input_status`` is True, status is set to ``completed`` on input
    items that support it.
    """
    items: list[responses.ResponseInputItemParam] = []
    image_detail = resolve_openai_image_detail(model_name)
    custom_call_ids: set[str] = set()

    attached = apply_inline_image_budget(attach_developer_messages(history), max_dimension=MAX_IMAGE_DIMENSION)
    for msg, attachment in attached:
        match msg:
            case message.SystemMessage():
                continue
            case message.UserMessage():
                items.append(
                    cast(
                        responses.ResponseInputItemParam,
                        {
                            "type": "message",
                            "role": "user",
                            "content": _build_user_content_parts(msg, attachment, image_detail=image_detail),
                        },
                    )
                )
            case message.ToolResultMessage():
                items.append(
                    _build_tool_result_item(
                        msg,
                        attachment,
                        function_call_output_string=function_call_output_string,
                        include_input_status=include_input_status,
                        image_detail=image_detail,
                        is_custom_call=enable_freeform and msg.call_id in custom_call_ids,
                    )
                )
            case message.AssistantMessage():
                assistant_text_parts: list[responses.ResponseOutputTextParam] = []
                current_text_phase: message.AssistantPhase | None = None
                pending_thinking_text: str | None = None
                pending_signature: str | None = None
                assistant_phase = msg.phase
                native_thinking_parts, degraded_for_message = split_thinking_parts(msg, model_name)
                native_thinking_ids = {id(part) for part in native_thinking_parts}
                if degraded_for_message:
                    degraded_text = "<thinking>\n" + "\n".join(degraded_for_message) + "\n</thinking>"
                    assistant_text_parts.append(
                        cast(
                            responses.ResponseOutputTextParam,
                            {"type": "output_text", "text": degraded_text},
                        )
                    )
                    current_text_phase = assistant_phase

                def flush_text(bound_phase: message.AssistantPhase | None = assistant_phase) -> None:
                    nonlocal assistant_text_parts, current_text_phase
                    if not assistant_text_parts:
                        return
                    assistant_item: dict[str, Any] = {
                        "type": "message",
                        "role": "assistant",
                        "content": assistant_text_parts,
                    }
                    effective_phase = current_text_phase if current_text_phase is not None else bound_phase
                    if effective_phase is not None:
                        assistant_item["phase"] = effective_phase
                    if include_input_status:
                        assistant_item["status"] = "completed"
                    items.append(
                        cast(
                            responses.ResponseInputItemParam,
                            assistant_item,
                        )
                    )
                    assistant_text_parts = []
                    current_text_phase = None

                def emit_reasoning() -> None:
                    nonlocal pending_thinking_text, pending_signature
                    if pending_thinking_text is None and pending_signature is None:
                        return
                    items.append(
                        convert_reasoning_inputs(
                            pending_thinking_text,
                            pending_signature,
                            include_status=include_input_status,
                        )
                    )
                    pending_thinking_text = None
                    pending_signature = None

                for part in msg.parts:
                    if isinstance(part, message.ThinkingTextPart):
                        if id(part) not in native_thinking_ids:
                            continue
                        emit_reasoning()
                        pending_thinking_text = part.text
                        continue
                    if isinstance(part, message.ThinkingSignaturePart):
                        if id(part) not in native_thinking_ids:
                            continue
                        pending_signature = part.signature
                        continue

                    emit_reasoning()
                    if isinstance(part, message.TextPart):
                        part_phase = part.phase if part.phase is not None else assistant_phase
                        if assistant_text_parts and current_text_phase != part_phase:
                            flush_text()
                        if not assistant_text_parts:
                            current_text_phase = part_phase
                        assistant_text_parts.append(
                            cast(
                                responses.ResponseOutputTextParam,
                                {"type": "output_text", "text": part.text},
                            )
                        )
                    elif isinstance(part, message.ToolCallPart):
                        flush_text()
                        if enable_freeform and part.custom_input is not None:
                            custom_call_ids.add(part.call_id)
                            custom_item: dict[str, Any] = {
                                "type": "custom_tool_call",
                                "name": part.tool_name,
                                "input": part.custom_input,
                                "call_id": part.call_id,
                            }
                            if part.id is not None:
                                custom_item["id"] = part.id
                            items.append(cast(responses.ResponseInputItemParam, custom_item))
                        else:
                            items.append(
                                cast(
                                    responses.ResponseInputItemParam,
                                    {
                                        "type": "function_call",
                                        "name": part.tool_name,
                                        "arguments": part.arguments_json,
                                        "call_id": part.call_id,
                                        "id": part.id,
                                    },
                                )
                            )

                emit_reasoning()
                flush_text()
            case _:
                continue

    return items


def convert_reasoning_inputs(
    text_content: str | None,
    signature: str | None,
    *,
    include_status: bool = False,
) -> responses.ResponseInputItemParam:
    result: dict[str, Any] = {"type": "reasoning"}
    result["summary"] = [
        {
            "type": "summary_text",
            "text": text_content or "",
        }
    ]
    if signature:
        result["encrypted_content"] = signature
    if include_status:
        result["status"] = "completed"
    return cast(responses.ResponseInputItemParam, result)


def convert_tool_schema(
    tools: list[llm_param.ToolSchema] | None,
    *,
    enable_freeform: bool = False,
) -> list[responses.ToolParam]:
    if tools is None:
        return []
    result: list[responses.ToolParam] = []
    for tool in tools:
        if enable_freeform and tool.freeform_format is not None:
            result.append(
                cast(
                    responses.ToolParam,
                    {
                        "type": "custom",
                        "name": tool.name,
                        "description": tool.description,
                        "format": {
                            "type": tool.freeform_format.type,
                            "syntax": tool.freeform_format.syntax,
                            "definition": tool.freeform_format.definition,
                        },
                    },
                )
            )
        else:
            result.append(
                cast(
                    responses.ToolParam,
                    {
                        "type": "function",
                        "name": tool.name,
                        "description": tool.description,
                        "parameters": canonicalize_json(tool.parameters),
                    },
                )
            )
    return result
