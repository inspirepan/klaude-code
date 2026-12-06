"""Away-summary ("while you were away" recap) generator.

Given a session, ask a small/fast LLM for a 1-2 sentence recap of where the
user left off. Mirrors `session_title.generate_session_title` in spirit:
one-shot non-streaming call, single synthesized user message, no tools.
"""

from __future__ import annotations

import asyncio
import contextlib
import re
from typing import Protocol

from klaude_code.agent.compaction.compaction import serialize_conversation
from klaude_code.agent.llm_request import request_auxiliary_text
from klaude_code.llm.client import LLMClientABC
from klaude_code.log import DebugType, log_debug
from klaude_code.prompts.away_summary import AWAY_SUMMARY_SYSTEM_PROMPT, AWAY_SUMMARY_USER_PROMPT
from klaude_code.protocol import llm_param, message, op
from klaude_code.session.session import Session

_AWAY_SUMMARY_MAX_TOKENS = 512

# Recap only needs recent context — truncate to avoid "prompt too long" on
# large sessions. 30 recent messages is plenty for "where we left off."
_RECENT_MESSAGE_WINDOW = 30


def _build_away_summary_user_message(transcript: str) -> message.UserMessage:
    body = AWAY_SUMMARY_USER_PROMPT.format(transcript=transcript)
    return message.UserMessage(parts=[message.TextPart(text=body)])


def _recent_recap_messages(session: Session, limit: int) -> list[message.Message]:
    """Pull the last `limit` recap messages (user/assistant/tool_result)."""

    messages: list[message.Message] = []
    for item in reversed(session.conversation_history):
        if isinstance(item, (message.UserMessage, message.AssistantMessage, message.ToolResultMessage)):
            messages.append(item)
            if len(messages) >= limit:
                break
    messages.reverse()
    return messages


# Label the model may prepend despite instructions; the TUI already shows one.
_LEADING_LABEL_RE = re.compile(r"^(?:recap|summary|回顾|总结|摘要)\s*[:：]\s*", re.IGNORECASE)


def _normalize_recap(raw: str) -> str | None:
    # Drop stray markdown emphasis/code markers before matching the label.
    text = re.sub(r"\*\*|__|`", "", raw).strip().strip("\"'“”‘’")
    text = _LEADING_LABEL_RE.sub("", text)
    text = re.sub(r"[ \t]*\n\s*", "\n", text).strip()
    if not text:
        return None
    return text


async def generate_away_summary(
    *,
    llm_client: LLMClientABC,
    session: Session,
    cancel: asyncio.Event | None = None,
) -> str | None:
    """Generate a short away-summary text. Returns None on empty session,
    abort, or error — never raises."""

    messages = _recent_recap_messages(session, _RECENT_MESSAGE_WINDOW)
    if not messages:
        return None

    transcript = serialize_conversation(messages)
    if not transcript.strip():
        return None

    call_param = llm_param.LLMCallParameter(
        input=[_build_away_summary_user_message(transcript)],
        system=AWAY_SUMMARY_SYSTEM_PROMPT,
        session_id=None,
    )
    call_param.max_tokens = _AWAY_SUMMARY_MAX_TOKENS
    call_param.tools = None

    log_debug("[AwaySummary] request", f"messages={len(messages)}", debug_type=DebugType.RESPONSE)

    if cancel is not None and cancel.is_set():
        return None

    try:
        output = await request_auxiliary_text(call_param, llm_client, cancel=cancel, retry=False)
    except asyncio.CancelledError:
        if cancel is not None and cancel.is_set():
            return None
        raise
    except Exception as exc:
        log_debug(f"[AwaySummary] generation failed: {exc}", debug_type=DebugType.RESPONSE)
        return None

    recap = _normalize_recap(output.text)
    log_debug("[AwaySummary] result", recap or "<empty>", debug_type=DebugType.RESPONSE)
    return recap


DEFAULT_IDLE_DELAY_SECONDS = 120


class AwaySummaryRuntime(Protocol):
    def current_session_id(self) -> str | None: ...

    def has_running_tasks(self) -> bool: ...

    async def submit(self, operation: op.Operation) -> str: ...


class AwaySummaryCoordinator:
    """Coordinator for the auto-triggered 'while you were away' recap.

    Triggers when a task finished, the TUI is back at the prompt, no key was
    pressed since, and the prompt stayed idle for the configured delay.
    Avoids DECSET 1004 terminal focus tracking to prevent prompt_toolkit flicker.
    """

    def __init__(
        self,
        *,
        runtime: AwaySummaryRuntime,
        idle_delay_seconds: float = DEFAULT_IDLE_DELAY_SECONDS,
    ) -> None:
        self._runtime = runtime
        self._idle_delay_seconds = idle_delay_seconds

        self._cancel_task: asyncio.Task[None] | None = None
        self._timer_task: asyncio.Task[None] | None = None
        self._eligible: bool = False
        self._prompt_active: bool = False
        self._started: bool = False

    async def start(self) -> None:
        if self._started:
            return
        self._started = True

    async def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._eligible = False
        self._prompt_active = False
        await self._cancel_cancel_task()
        await self._cancel_timer()

    def notify_task_finished(self) -> None:
        if not self._started:
            return
        self._eligible = True
        if self._prompt_active:
            self._arm_timer()

    def notify_prompt_started(self) -> None:
        if not self._started:
            return
        self._prompt_active = True
        if self._eligible:
            self._arm_timer()

    def notify_prompt_ended(self) -> None:
        if not self._started:
            return
        self._prompt_active = False
        self._schedule_cancel_timer()

    def notify_user_activity(self) -> None:
        if not self._started or not self._prompt_active or not self._eligible:
            return
        self._eligible = False
        self._schedule_cancel_timer()

    def _schedule_cancel_timer(self) -> None:
        if self._cancel_task is not None and not self._cancel_task.done():
            self._cancel_task.cancel()
        self._cancel_task = asyncio.create_task(self._cancel_timer())

    async def _cancel_cancel_task(self) -> None:
        task = self._cancel_task
        self._cancel_task = None
        if task is None or task.done() or task is asyncio.current_task():
            return
        task.cancel()
        with contextlib.suppress(BaseException):
            await task

    def _arm_timer(self) -> None:
        if not self._prompt_active or not self._eligible:
            return
        if self._timer_task is not None and not self._timer_task.done():
            self._timer_task.cancel()
        self._timer_task = asyncio.create_task(self._idle_timer())

    async def _cancel_timer(self) -> None:
        task = self._timer_task
        self._timer_task = None
        if task is None or task.done():
            return
        task.cancel()
        with contextlib.suppress(BaseException):
            await task

    async def _idle_timer(self) -> None:
        try:
            await asyncio.sleep(self._idle_delay_seconds)
        except asyncio.CancelledError:
            return

        if self._timer_task is asyncio.current_task():
            self._timer_task = None

        if not self._prompt_active or not self._eligible:
            return

        if self._runtime.has_running_tasks():
            log_debug("[AwaySummary] task in progress; skip idle submit", debug_type=DebugType.EXECUTION)
            return

        await self._submit_operation()

    async def _submit_operation(self) -> None:
        session_id = self._runtime.current_session_id()
        if session_id is None:
            return
        self._eligible = False
        try:
            await self._runtime.submit(
                op.GenerateAwaySummaryOperation(session_id=session_id, source="auto"),
            )
        except Exception as exc:
            log_debug(f"[AwaySummary] submit failed: {exc}", debug_type=DebugType.EXECUTION)
