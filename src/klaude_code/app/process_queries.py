"""Session snapshots and read-only history/interaction presentation for IPC and CLI."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel

from klaude_code.app.session_state import derive_session_status
from klaude_code.protocol import message, user_interaction
from klaude_code.protocol.models.session_status import (
    SessionAttention,
    SessionContinuation,
    SessionOwnedTasks,
    SessionStatus,
    SessionTurnResult,
)
from klaude_code.session import Session
from klaude_code.session.ledger import is_auto_user_message

if TYPE_CHECKING:
    from klaude_code.protocol.user_interaction import PendingUserInteractionRequest

_ACTIVITY_ARG_KEYS = (
    "command",
    "file_path",
    "path",
    "pattern",
    "prompt",
    "description",
    "url",
    "question",
    "skill",
)


def format_tool_call_activity(tool_name: str, arguments: str, *, max_len: int = 80) -> str:
    """Render a tool call as a one-line activity label, e.g. ``Bash: uv run pytest``."""
    detail = ""
    try:
        parsed: Any = json.loads(arguments)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        for key in _ACTIVITY_ARG_KEYS:
            value = parsed.get(key)
            if isinstance(value, str) and value.strip():
                detail = value.strip()
                break
        else:
            detail = json.dumps(parsed, ensure_ascii=False)
    elif arguments:
        detail = arguments
    detail = " ".join(detail.split())
    label = f"{tool_name}: {detail}" if detail else tool_name
    if len(label) > max_len:
        label = label[: max_len - 1] + "…"
    return label


def serialize_pending_request(request: PendingUserInteractionRequest) -> dict[str, Any]:
    payload = request.payload
    if isinstance(payload, user_interaction.AskUserQuestionRequestPayload):
        first = payload.questions[0] if payload.questions else None
        return {
            "request_id": request.request_id,
            "source_session_id": request.session_id,
            "type": "question",
            "prompt": first.question if first is not None else "",
            "options": [
                {"index": index, "label": option.label, "description": option.description}
                for index, option in enumerate(first.options if first is not None else [], start=1)
            ],
            "multi_select": first.multi_select if first is not None else False,
            "question_count": len(payload.questions),
        }
    return {
        "request_id": request.request_id,
        "source_session_id": request.session_id,
        "type": "choice",
        "prompt": payload.question,
        "options": [
            {"index": index, "label": option.label, "description": option.description}
            for index, option in enumerate(payload.options, start=1)
        ],
        "multi_select": False,
        "question_count": 1,
    }


def _last_assistant_text(history: list[message.HistoryEvent]) -> str:
    for item in reversed(history):
        if isinstance(item, message.AssistantMessage):
            text = message.join_text_parts(item.parts)
            if text.strip():
                return text
    return ""


class BriefToolCall(BaseModel):
    call_id: str
    activity: str
    status: Literal["pending", "success", "error", "aborted"]


class BriefTurnActivity(BaseModel):
    last_user_message: str = ""
    recent_tool_calls: list[BriefToolCall] = []
    recent_assistant_messages: list[str] = []
    assistant_streaming: bool = False


def _brief_turn_activity(history: list[message.HistoryEvent], *, streaming_text: str = "") -> BriefTurnActivity:
    """Summarize the latest user turn without including tool output or reasoning."""
    activity = BriefTurnActivity()
    results: dict[str, message.ToolResultMessage] = {}
    for item in reversed(history):
        if isinstance(item, message.UserMessage) and not is_auto_user_message(item):
            text = message.join_text_parts(item.parts)
            text = " ".join(text.split())
            activity.last_user_message = text[:299] + "…" if len(text) > 300 else text
            break
        if isinstance(item, message.ToolResultMessage):
            results[item.call_id] = item
        elif isinstance(item, message.AssistantMessage):
            text = message.join_text_parts(item.parts)
            if text.strip() and len(activity.recent_assistant_messages) < 5:
                activity.recent_assistant_messages.append(text)
            for part in reversed(item.parts):
                if isinstance(part, message.ToolCallPart) and len(activity.recent_tool_calls) < 5:
                    result = results.get(part.call_id)
                    activity.recent_tool_calls.append(
                        BriefToolCall(
                            call_id=part.call_id,
                            activity=format_tool_call_activity(part.tool_name, part.arguments_json, max_len=120),
                            status=result.status if result is not None else "pending",
                        )
                    )
    activity.recent_tool_calls.reverse()
    activity.recent_assistant_messages.reverse()
    if streaming_text.strip():
        activity.recent_assistant_messages = [*activity.recent_assistant_messages, streaming_text][-5:]
        activity.assistant_streaming = True
    for index, text in enumerate(activity.recent_assistant_messages[:-1]):
        if len(text) > 300:
            marker = "\n… [middle truncated] …\n"
            keep = (300 - len(marker)) // 2
            activity.recent_assistant_messages[index] = text[:keep] + marker + text[-keep:]
    return activity


def _render_transcript_items(history: list[message.HistoryEvent]) -> list[str]:
    blocks: list[str] = []
    for item in history:
        if isinstance(item, message.UserMessage):
            text = message.join_text_parts(item.parts)
            if text.strip():
                blocks.append(f"user> {text}")
        elif isinstance(item, message.AssistantMessage):
            text = message.join_text_parts(item.parts)
            if text.strip():
                blocks.append(text)
            for part in item.parts:
                if isinstance(part, message.ToolCallPart):
                    blocks.append(f"[{format_tool_call_activity(part.tool_name, part.arguments_json, max_len=120)}]")
        elif isinstance(item, message.ToolResultMessage):
            result = " ".join(item.output_text.split())
            if len(result) > 200:
                result = result[:199] + "…"
            if result:
                blocks.append(f"  -> {result}")
    return blocks


def _render_turns(history: list[message.HistoryEvent], turns: int) -> str:
    """Render the last N user+assistant turns as plain text."""
    turn_starts = [
        index
        for index, item in enumerate(history)
        if isinstance(item, message.UserMessage) and item.source != "bash_mode"
    ]
    if not turn_starts:
        return "\n\n".join(_render_transcript_items(history))
    start = turn_starts[-turns] if turns <= len(turn_starts) else 0
    return "\n\n".join(_render_transcript_items(history[start:]))


def persisted_status(session: Session) -> SessionStatus:
    active = session.runtime.active_turn
    return derive_session_status(
        session_id=session.id,
        facts=session.runtime,
        running=active is not None and active.started,
        queued=active is not None and not active.started,
        attention=[],
        continuation=SessionContinuation(),
        owned=SessionOwnedTasks(),
    )


def offline_status(session: Session) -> SessionStatus:
    facts = session.runtime.model_copy(deep=True)
    attention = []
    if facts.active_turn is not None:
        facts.last_turn = SessionTurnResult(id=facts.active_turn.id, result="interrupted", reason="process_exit")
        facts.active_turn = None
        attention.append(SessionAttention(kind="paused", code="process_exit", source_session_id=session.id))
    return derive_session_status(
        session_id=session.id,
        facts=facts,
        running=False,
        queued=False,
        attention=attention,
        continuation=SessionContinuation(),
        owned=SessionOwnedTasks(),
    )


def session_snapshot(
    session: Session,
    *,
    status: SessionStatus | None = None,
    pending: bool = False,
    turns: int | None = None,
    transcript: bool = False,
    summary_only: bool = False,
) -> dict[str, Any]:
    status = status or offline_status(session)
    result: dict[str, Any] = {
        "id": session.id,
        "session_id": session.id,
        "name": session.name,
        "group": session.group,
        "agent_type": session.agent_type,
        "spawn_kind": session.spawn_kind,
        "parent_session_id": session.parent_session_id,
        "state": status.category,
        "status": status.model_dump(mode="json"),
        "model": session.model_config_name or session.model_name,
        "work_dir": str(session.work_dir),
        "title": session.title,
        "messages_count": session.messages_count,
        "created_at": session.created_at,
        "updated_at": session.updated_at,
        "archived": session.archived,
        "activity": status.execution,
        "pending": pending,
        "todos": [item.model_dump(mode="json") for item in session.todos],
        "file_change_summary": session.file_change_summary.model_dump(mode="json"),
    }
    if summary_only:
        return result
    history = session.conversation_history
    output = (
        "\n\n".join(_render_transcript_items(history))
        if transcript
        else _render_turns(history, turns)
        if turns is not None and turns > 0
        else _last_assistant_text(history)
    )
    activity = _brief_turn_activity(history)
    usage = session.last_request_usage
    result.update(
        {
            "output": output,
            **activity.model_dump(),
            "last_assistant_message": _last_assistant_text(history),
            "current_tool_call": None,
            "usage": usage.model_dump(mode="json") if usage is not None else None,
            "user_messages": session.user_messages,
            "user_message_count": len(session.user_messages),
        }
    )
    return result
