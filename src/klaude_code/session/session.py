from __future__ import annotations

import asyncio
import heapq
import json
import re
import time
import uuid
from bisect import bisect_left
from collections import defaultdict, deque
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, cast

from pydantic import BaseModel, Field, PrivateAttr, ValidationError

from klaude_code.const import ProjectPaths
from klaude_code.prompts.compaction import FORK_SUMMARY_USER_PREFIX
from klaude_code.prompts.messages import REWIND_REMINDER_TEMPLATE, TOOL_INTERRUPTED_MESSAGE
from klaude_code.protocol import events, llm_param, message, tools
from klaude_code.protocol.models import (
    FileChangeSummary,
    FileStatus,
    SessionIdUIExtra,
    SubAgentState,
    TaskMetadataItem,
    TodoItem,
    Usage,
)
from klaude_code.protocol.models.session_status import (
    SessionActiveTurn,
    SessionControl,
    SessionError,
    SessionRuntimeFacts,
    SessionTurnResult,
)
from klaude_code.session.codec import decode_jsonl_line
from klaude_code.session.history import (
    compaction_cut,
    extract_xml_tag,
    last_request_usage,
    scan_history,
    update_last_request_usage,
)
from klaude_code.session.ledger import is_auto_user_message, is_fork_context_message
from klaude_code.session.meta import parse_session_meta, read_json_dict
from klaude_code.session.store import JsonlSessionStore, UserInputFlushResult, build_meta_snapshot
from klaude_code.session.store_registry import get_store_for_path

_FORK_TITLE_PREFIX = "Fork · "


def _is_user_input(item: message.HistoryEvent) -> bool:
    return isinstance(item, message.UserMessage) and item.source in (None, "user") and not is_auto_user_message(item)


def _fork_context_history(history: list[message.HistoryEvent]) -> list[message.HistoryEvent]:
    # Nested forks can inherit earlier identity reminders; the last one is their own.
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        if isinstance(item, message.UserMessage) and is_fork_context_message(item):
            return history[index:]
    return history


def _first_prompt_text(history: list[message.HistoryEvent]) -> str:
    """The spawning prompt of a sub-agent session: its first real user message.

    Skips the fork-context system reminder a forked child is seeded with.
    """
    for item in _fork_context_history(history):
        if not isinstance(item, message.UserMessage):
            continue
        text = message.join_text_parts(item.parts)
        if text.strip() and not text.lstrip().startswith("<system-reminder>"):
            return text
    return ""


class Session(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    work_dir: Path
    title: str | None = None
    conversation_history: list[message.HistoryEvent] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]
    cache_warm_requests: list[message.LLMRequestEntry] = Field(default_factory=list, exclude=True)
    sub_agent_state: SubAgentState | None = None
    file_tracker: dict[str, FileStatus] = Field(default_factory=dict)
    file_change_summary: FileChangeSummary = Field(default_factory=FileChangeSummary)
    background_task_ids: set[str] = Field(default_factory=set)
    todos: list[TodoItem] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]
    steering_queue: list[message.QueuedUserInput] = Field(default_factory=list)  # pyright: ignore[reportUnknownVariableType]
    follow_up_queue: list[message.QueuedUserInput] = Field(default_factory=list)
    headless_queued_turn: message.QueuedUserInput | None = None
    runtime: SessionRuntimeFacts = Field(default_factory=SessionRuntimeFacts)
    model_name: str | None = None
    archived: bool = False

    # Headless process metadata (set by `klaude run`).
    # spawn_kind is None for interactive sessions, "headless" for `klaude run`.
    name: str | None = None
    group: str | None = None
    agent_type: str | None = None
    spawn_kind: str | None = None
    # No human can answer in this session tree (`klaude run`). Sub-agents
    # inherit it. Interactive resume clears it.
    unattended: bool = False
    # Set on sessions spawned by another session's Agent tool call.
    parent_session_id: str | None = None
    # Vanilla mode (basic tools, no system prompts) is a per-session flag.
    vanilla: bool = False

    model_config_name: str | None = None
    model_from_role: bool = False
    model_thinking: llm_param.Thinking | None = None
    model_effort: str | None = None
    prompt_cache_key: str | None = None
    created_at: float = Field(default_factory=lambda: time.time())
    updated_at: float = Field(default_factory=lambda: time.time())
    need_todo_empty_cooldown_counter: int = Field(exclude=True, default=0)
    need_todo_not_used_cooldown_counter: int = Field(exclude=True, default=0)

    _messages_count_cache: int | None = PrivateAttr(default=None)
    _user_messages_cache: list[str] | None = PrivateAttr(default=None)
    _last_request_usage: Usage | None = PrivateAttr(default=None)
    _store: JsonlSessionStore = PrivateAttr(default=None)  # ty: ignore[invalid-assignment]  # set in model_post_init
    # Zero-based events.jsonl line of every item in ``conversation_history``,
    # kept parallel to it. ``_line_count`` is the number of physical lines
    # written so far (undecodable ones included), i.e. the line the next
    # appended item gets.
    _history_lines: list[int] = PrivateAttr(default_factory=list)
    _line_count: int = PrivateAttr(default=0)
    _user_input_flush: asyncio.Future[UserInputFlushResult | None] | None = PrivateAttr(default=None)
    _background_task_flush: asyncio.Future[UserInputFlushResult | None] | None = PrivateAttr(default=None)
    _pending_idempotent_flushes: list[tuple[asyncio.Future[UserInputFlushResult | None], int]] = PrivateAttr(
        default_factory=list
    )

    def model_post_init(self, __context: Any) -> None:
        self._store = get_store_for_path(self.work_dir)
        if self.prompt_cache_key is None:
            self.prompt_cache_key = self.id
        # A session constructed with history in hand (fork previews, tests)
        # has no file behind it yet: line indices mirror the list.
        self._history_lines = list(range(len(self.conversation_history)))
        self._line_count = len(self.conversation_history)

    def line_index_of(self, active_index: int) -> int:
        """Events.jsonl line of ``conversation_history[active_index]``.

        An index at (or past) the end resolves to the line the next appended
        item will occupy, so ``first_kept_line`` can express "keep nothing".
        """
        if active_index >= len(self._history_lines):
            return self._line_count
        return self._history_lines[max(active_index, 0)]

    def compaction_start_index(self, entry: message.CompactionEntry) -> int:
        return compaction_cut(entry, self._history_lines, len(self.conversation_history))

    @property
    def messages_count(self) -> int:
        """Count of user, assistant messages, and tool results in conversation history."""
        if self._messages_count_cache is None:
            self._messages_count_cache = sum(
                1
                for it in self.conversation_history
                if isinstance(it, (message.UserMessage, message.AssistantMessage, message.ToolResultMessage))
            )
        return self._messages_count_cache

    @property
    def last_request_usage(self) -> Usage | None:
        """Usage from the latest valid request after the last context reset."""
        return self._last_request_usage

    def _invalidate_messages_count_cache(self) -> None:
        self._messages_count_cache = None

    @property
    def user_messages(self) -> list[str]:
        """Only operator-authored user message contents in this session.

        This is used for session selection UI and search, and is also persisted
        in meta.json to avoid scanning events.jsonl for every session.
        """

        if self._user_messages_cache is None:
            self._user_messages_cache = [
                message.join_text_parts(it.parts)
                for it in self.conversation_history
                if isinstance(it, message.UserMessage) and _is_user_input(it) and message.join_text_parts(it.parts)
            ]
        return self._user_messages_cache

    @classmethod
    def paths(cls, work_dir: Path) -> ProjectPaths:
        return get_store_for_path(work_dir).paths

    @classmethod
    def exists(cls, id: str, work_dir: Path) -> bool:
        """Return True if a persisted session exists for the given project."""

        paths = cls.paths(work_dir)
        return paths.meta_file(id).exists() or paths.events_file(id).exists()

    @classmethod
    def has_user_messages(cls, id: str, work_dir: Path) -> bool:
        """Return True when the session contains at least one non-empty user message."""

        raw = read_json_dict(cls.paths(work_dir).meta_file(id))
        if raw is not None and raw.get("user_messages_filtered") is True:
            user_messages_raw = raw.get("user_messages")
            if isinstance(user_messages_raw, list):
                return any(isinstance(msg, str) and bool(msg.strip()) for msg in cast(list[object], user_messages_raw))

        try:
            return bool(cls.load(id, work_dir=work_dir).user_messages)
        except (OSError, json.JSONDecodeError, ValidationError, ValueError):
            return False

    @classmethod
    def create(cls, id: str | None = None, *, work_dir: Path) -> Session:
        return Session(id=id or uuid.uuid4().hex, work_dir=work_dir)

    @classmethod
    def load_meta(cls, id: str, work_dir: Path) -> Session:
        store = get_store_for_path(work_dir)
        raw = store.load_meta(id)
        if raw is None:
            return Session(id=id, work_dir=work_dir)

        meta = parse_session_meta(raw, work_dir=work_dir)

        return Session(
            id=id,
            work_dir=meta.work_dir,
            sub_agent_state=meta.sub_agent_state,
            file_tracker=meta.file_tracker,
            file_change_summary=meta.file_change_summary,
            background_task_ids=meta.background_task_ids,
            todos=meta.todos,
            created_at=meta.created_at,
            updated_at=meta.updated_at,
            title=meta.title,
            model_name=meta.model_name,
            archived=meta.archived,
            model_config_name=meta.model_config_name,
            model_from_role=meta.model_from_role,
            model_thinking=meta.model_thinking,
            model_effort=meta.model_effort,
            prompt_cache_key=meta.prompt_cache_key,
            steering_queue=meta.steering_queue,
            follow_up_queue=meta.follow_up_queue,
            headless_queued_turn=meta.headless_queued_turn,
            runtime=meta.runtime,
            name=meta.name,
            group=meta.group,
            agent_type=meta.agent_type,
            spawn_kind=meta.spawn_kind,
            unattended=meta.unattended,
            parent_session_id=meta.parent_session_id,
            vanilla=meta.vanilla,
        )

    @classmethod
    def load(cls, id: str, work_dir: Path) -> Session:
        session = cls.load_meta(id, work_dir)
        session._restore_history(session._store.load_session_history_lines(id))
        return session

    def _restore_history(self, rows: Sequence[tuple[int, message.HistoryEvent | None]]) -> None:
        self._last_request_usage = last_request_usage(item for _, item in rows if item is not None)
        scan = scan_history(rows)
        self.conversation_history = scan.active
        self.cache_warm_requests = scan.cache_warm_requests
        self._history_lines = scan.active_lines
        self._line_count = len(rows)

    @classmethod
    def persist_headless_queued_turn(
        cls,
        session_id: str,
        work_dir: Path,
        *,
        queued_turn: message.QueuedUserInput | None = None,
        expected_turn_id: str | None = None,
    ) -> bool:
        updates: dict[str, Any] = {
            "headless_queued_turn": queued_turn.model_dump(mode="json", exclude_none=True)
            if queued_turn is not None
            else None,
            "headless_queued_prompt": None,
            "headless_queued_turn_id": None,
            "headless_queued_at": None,
        }
        if queued_turn is not None:
            session = cls.load_meta(session_id, work_dir)
            session.runtime.active_turn = SessionActiveTurn(id=queued_turn.id, started=False)
            updates["runtime"] = session.runtime.model_dump(mode="json")
        store = get_store_for_path(work_dir)
        if expected_turn_id is not None:
            return store.update_meta_if_queued_id(
                session_id,
                expected_id=expected_turn_id,
                updates=updates,
            )
        return store.update_meta(session_id, updates)

    @classmethod
    def persist_headless_completed_turn(cls, session_id: str, work_dir: Path, *, turn_id: str) -> bool:
        session = cls.load_meta(session_id, work_dir)
        session.runtime.completed_input_id = turn_id
        return session.persist_runtime()

    @classmethod
    def persist_headless_failed(cls, session_id: str, work_dir: Path, *, failed: bool) -> None:
        session = cls.load_meta(session_id, work_dir)
        session.runtime.error = SessionError(message="Execution failed.") if failed else None
        session.persist_runtime()

    def persist_runtime(self) -> bool:
        self.ensure_meta_exists()
        return self._store.update_meta(
            self.id,
            {
                "runtime": self.runtime.model_dump(mode="json"),
                "headless_failed": None,
                "headless_completed_turn_id": None,
            },
            raise_on_error=True,
        )

    def begin_turn(self, turn_id: str) -> None:
        self.runtime.active_turn = SessionActiveTurn(id=turn_id, started=True)
        self.runtime.error = None
        self.persist_runtime()

    def finish_turn(self, result: str, *, reason: str | None = None) -> None:
        active = self.runtime.active_turn
        if active is None:
            return
        self.runtime.last_turn = SessionTurnResult.model_validate({"id": active.id, "result": result, "reason": reason})
        self.runtime.active_turn = None
        self.persist_runtime()

    def resume(self) -> None:
        self.runtime.control = SessionControl()
        self.runtime.error = None
        self.runtime.peer_turns = 0
        self.persist_runtime()

    def append_history(
        self,
        items: Sequence[message.HistoryEvent],
        *,
        deduplicate_user_inputs: bool = False,
        deduplicate_background_tasks: bool = False,
    ) -> None:
        if not items:
            return

        write_items = items
        if deduplicate_background_tasks:
            existing_tasks = {
                item.background_task_id
                for item in self.conversation_history
                if isinstance(item, TaskMetadataItem) and item.background_task_id is not None
            }
            items = [
                item
                for item in items
                if not isinstance(item, TaskMetadataItem) or item.background_task_id not in existing_tasks
            ]
        if deduplicate_user_inputs:
            existing_ids = {item.id for item in self.conversation_history if isinstance(item, message.UserMessage)}
            items = [
                item
                for item in items
                if not isinstance(item, message.UserMessage) or item.id is None or item.id not in existing_ids
            ]

        # Warming records occupy ledger lines without shifting conversation indices.
        for line, item in enumerate(items, self._line_count):
            if isinstance(item, message.LLMRequestEntry) and item.kind == "cache_warm":
                self.cache_warm_requests.append(item)
            else:
                self.conversation_history.append(item)
                self._history_lines.append(line)
        self._line_count += len(items)
        self._last_request_usage = update_last_request_usage(self._last_request_usage, items)
        self._invalidate_messages_count_cache()

        new_user_messages = [
            message.join_text_parts(it.parts)
            for it in items
            if isinstance(it, message.UserMessage) and _is_user_input(it) and message.join_text_parts(it.parts)
        ]
        if new_user_messages:
            if self._user_messages_cache is None:
                # Build from full history once to ensure correctness when resuming older sessions.
                self._user_messages_cache = [
                    message.join_text_parts(it.parts)
                    for it in self.conversation_history
                    if isinstance(it, message.UserMessage) and _is_user_input(it) and message.join_text_parts(it.parts)
                ]
            else:
                self._user_messages_cache.extend(new_user_messages)

        if self.created_at <= 0:
            self.created_at = time.time()
        self.updated_at = time.time()

        meta = build_meta_snapshot(
            session_id=self.id,
            work_dir=self.work_dir,
            title=self.title,
            file_tracker=self.file_tracker,
            file_change_summary=self.file_change_summary,
            background_task_ids=self.background_task_ids,
            todos=list(self.todos),
            user_messages=self.user_messages,
            created_at=self.created_at,
            updated_at=self.updated_at,
            messages_count=self.messages_count,
            model_name=self.model_name,
            archived=self.archived,
            model_config_name=self.model_config_name,
            model_from_role=self.model_from_role,
            model_thinking=self.model_thinking,
            model_effort=self.model_effort,
            prompt_cache_key=self.prompt_cache_key,
            steering_queue=self.steering_queue,
            follow_up_queue=self.follow_up_queue,
            headless_queued_turn=self.headless_queued_turn,
            runtime=self.runtime,
            name=self.name,
            group=self.group,
            agent_type=self.agent_type,
            spawn_kind=self.spawn_kind,
            unattended=self.unattended,
            parent_session_id=self.parent_session_id,
            vanilla=self.vanilla,
        )
        flush = self._store.append_and_flush(
            session_id=self.id,
            items=write_items,
            meta=meta,
            deduplicate_user_inputs=deduplicate_user_inputs,
            deduplicate_background_tasks=deduplicate_background_tasks,
        )
        if deduplicate_user_inputs:
            self._user_input_flush = flush
        if deduplicate_background_tasks:
            self._background_task_flush = flush
        if flush is not None and (deduplicate_user_inputs or deduplicate_background_tasks):
            self._pending_idempotent_flushes.append((flush, self._line_count))

    async def wait_for_background_task_flush(self) -> None:
        # Capture this batch's receipt; a later ordinary append cannot confirm it.
        flush = self._background_task_flush
        if flush is not None:
            await asyncio.shield(flush)
            if self._background_task_flush is flush:
                self._settle_idempotent_flushes(flush)
                self._background_task_flush = None

    def set_steering_queue(self, items: Sequence[message.QueuedUserInput]) -> None:
        previous = self.steering_queue
        self.steering_queue = [item.model_copy(deep=True) for item in items]
        payload = [item.model_dump(mode="json", exclude_none=True) for item in self.steering_queue]
        # Keep the steering queue's historical on-disk key.
        updates = {"follow_up_queue": payload or None}
        try:
            if not self._store.update_meta(self.id, updates, raise_on_error=True):
                self.ensure_meta_exists()
                if not self._store.update_meta(self.id, updates, raise_on_error=True):
                    raise OSError(f"Could not persist follow-up queue for session {self.id}")
        except BaseException:
            self.steering_queue = previous
            raise

    def set_follow_up_queue(self, items: Sequence[message.QueuedUserInput]) -> None:
        previous = self.follow_up_queue
        self.follow_up_queue = [item.model_copy(deep=True) for item in items]
        updates = {
            "pending_follow_ups": [item.model_dump(mode="json", exclude_none=True) for item in self.follow_up_queue]
            or None
        }
        try:
            if not self._store.update_meta(self.id, updates, raise_on_error=True):
                self.ensure_meta_exists()
                if not self._store.update_meta(self.id, updates, raise_on_error=True):
                    raise OSError(f"Could not persist follow-up queue for session {self.id}")
        except BaseException:
            self.follow_up_queue = previous
            raise

    def update_title(self, title: str | None) -> bool:
        normalized = title.strip() if isinstance(title, str) else None
        if normalized == "":
            normalized = None
        if self.title == normalized:
            return False
        self.title = normalized
        self._store.update_meta(self.id, {"title": normalized})
        return True

    def persist_model_state(self) -> None:
        """Persist current model, effort, and thinking settings to session metadata."""
        updates: dict[str, Any] = {
            "model_name": self.model_name,
            "model_config_name": self.model_config_name,
            "model_from_role": self.model_from_role,
            "model_thinking": self.model_thinking.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
            if self.model_thinking
            else None,
            "model_effort": self.model_effort,
            "model_effort_recorded": True,
        }
        if not self._store.update_meta(self.id, updates):
            self.ensure_meta_exists()

    def ensure_meta_exists(self) -> None:
        meta = build_meta_snapshot(
            session_id=self.id,
            work_dir=self.work_dir,
            title=self.title,
            file_tracker=self.file_tracker,
            file_change_summary=self.file_change_summary,
            background_task_ids=self.background_task_ids,
            todos=list(self.todos),
            user_messages=self.user_messages,
            created_at=self.created_at,
            updated_at=self.updated_at,
            messages_count=self.messages_count,
            model_name=self.model_name,
            archived=self.archived,
            model_config_name=self.model_config_name,
            model_from_role=self.model_from_role,
            model_thinking=self.model_thinking,
            model_effort=self.model_effort,
            prompt_cache_key=self.prompt_cache_key,
            steering_queue=self.steering_queue,
            follow_up_queue=self.follow_up_queue,
            headless_queued_turn=self.headless_queued_turn,
            runtime=self.runtime,
            name=self.name,
            group=self.group,
            agent_type=self.agent_type,
            spawn_kind=self.spawn_kind,
            unattended=self.unattended,
            parent_session_id=self.parent_session_id,
            vanilla=self.vanilla,
        )
        self._store.create_meta_if_missing(self.id, meta)

    def retract_last_user_message(self, text: str) -> bool:
        """Withdraw the most recent user message from active history.

        Storage stays append-only: the message is removed in memory and a
        ``RetractEntry`` marker is persisted; loading replays the marker via
        ``rebuild_loaded_history``. ``text`` must match the message exactly —
        a mismatch means the anchor drifted (e.g. a queued steering message landed)
        and retracting would lose the wrong message, so nothing happens.
        """
        for idx in range(len(self.conversation_history) - 1, -1, -1):
            item = self.conversation_history[idx]
            if not isinstance(item, message.UserMessage):
                continue
            if message.join_text_parts(item.parts) != text:
                return False
            # The line mapping is only absent for a history assembled outside
            # append_history/load (test fixtures); the entry then falls back to
            # its text anchor.
            retracted_line = self._history_lines[idx] if idx < len(self._history_lines) else None
            del self.conversation_history[idx]
            if idx < len(self._history_lines):
                del self._history_lines[idx]
            self._invalidate_messages_count_cache()
            self._user_messages_cache = None
            # append_history rebuilds the meta snapshot (user_messages, counts)
            # from the already-trimmed history and resets _last_request_usage —
            # the retraction changes the prompt prefix, so the next request is
            # an expected cache miss, not a cache-break to warn about.
            self.append_history([message.RetractEntry(retracted_text=text, retracted_line=retracted_line)])
            return True
        return False

    @staticmethod
    def _strip_dangling_tool_calls(items: list[message.HistoryEvent]) -> list[message.HistoryEvent]:
        """Patch dangling tool_call parts that have no matching ToolResultMessage.

        For each dangling tool_call, a synthetic aborted ToolResultMessage is
        appended right after the AssistantMessage so the LLM knows the call was
        interrupted.  All major LLM APIs require every tool_use to have a paired
        tool_result.
        """
        answered_call_ids: set[str] = {it.call_id for it in items if isinstance(it, message.ToolResultMessage)}

        result: list[message.HistoryEvent] = []
        for item in items:
            if not isinstance(item, message.AssistantMessage):
                result.append(item)
                continue

            result.append(item)

            for part in item.parts:
                if isinstance(part, message.ToolCallPart) and part.call_id not in answered_call_ids:
                    result.append(
                        message.ToolResultMessage(
                            call_id=part.call_id,
                            tool_name=part.tool_name,
                            output_text=TOOL_INTERRUPTED_MESSAGE,
                            status="error",
                        )
                    )

        return result

    def get_llm_history(self, *, until_index: int | None = None) -> list[message.HistoryEvent]:
        """Return the LLM-facing history view with compaction summary injected.

        When ``until_index`` is provided, only conversation items before that
        index are considered. Passing a cut index preserves cache prefix
        matching: the returned list shares its prefix with the un-cut view up
        to the same boundary the parent request saw.
        """
        history = self.conversation_history if until_index is None else self.conversation_history[:until_index]

        def _convert(item: message.HistoryEvent) -> message.HistoryEvent:
            # Legacy: RewindEntry is no longer written; kept so old sessions load.
            if isinstance(item, message.RewindEntry):
                return message.DeveloperMessage(
                    parts=[
                        message.TextPart(text=REWIND_REMINDER_TEMPLATE.format(rationale=item.rationale, note=item.note))
                    ]
                )
            if isinstance(item, message.ForkSummaryEntry):
                # ForkSummaryEntry sits at the END of the new session's kept
                # prefix (unlike CompactionEntry, which projects as a leading
                # boundary message). Continuation is covered by the prefix
                # wording; the entry text stays pure summary.
                return message.UserMessage(parts=[message.TextPart(text=FORK_SUMMARY_USER_PREFIX + item.summary)])
            return item

        last_compaction: message.CompactionEntry | None = None
        last_compaction_idx: int = -1
        for idx in range(len(history) - 1, -1, -1):
            item = history[idx]
            if isinstance(item, message.CompactionEntry):
                last_compaction = item
                last_compaction_idx = idx
                break
        if last_compaction is None:
            result = [_convert(it) for it in history if not isinstance(it, message.CompactionEntry)]
            return self._strip_dangling_tool_calls(result)

        summary_message = message.UserMessage(parts=[message.TextPart(text=last_compaction.summary)])
        # Respect the slice: if first_kept_index points past ``history`` (e.g.
        # caller cut right after the CompactionEntry), fall back to items just
        # after the compaction boundary within the slice.
        kept_start = last_compaction.first_kept_index
        if kept_start > len(history):
            kept_start = last_compaction_idx + 1
        if last_compaction.first_kept_line is not None:
            kept = [
                it
                for index, it in enumerate(history)
                if self._history_lines[index] >= last_compaction.first_kept_line
                and not isinstance(it, message.CompactionEntry)
            ]
        else:
            kept = [it for it in history[kept_start:] if not isinstance(it, message.CompactionEntry)]

        # Guard against old/bad persisted compaction boundaries that start with tool results.
        # Tool results must not appear without their corresponding assistant tool call.
        if kept and isinstance(kept[0], message.ToolResultMessage):
            first_non_tool = 0
            while first_non_tool < len(kept) and isinstance(kept[first_non_tool], message.ToolResultMessage):
                first_non_tool += 1
            kept = kept[first_non_tool:]

        result = [summary_message, *[_convert(it) for it in kept]]
        return self._strip_dangling_tool_calls(result)

    def copy_history_prefix(self, *, until_index: int | None = None) -> list[message.HistoryEvent]:
        """Copy the active prefix with compaction anchors rebased to a new ledger."""
        history = (
            self.conversation_history[:until_index]
            if until_index is not None and until_index >= 0
            else self.conversation_history
        )
        copied = [item.model_copy(deep=True) for item in history]
        for item in copied:
            if isinstance(item, message.CompactionEntry) and item.first_kept_line is not None:
                kept = bisect_left(self._history_lines, item.first_kept_line, hi=len(copied))
                item.first_kept_index = item.first_kept_line = kept
        return copied

    def fork(self, *, new_id: str | None = None, until_index: int | None = None) -> Session:
        """Create a new session as a fork of the current session.

        The forked session copies metadata and conversation history, but does not
        modify the current session.

        Args:
            new_id: Optional ID for the forked session.
            until_index: If provided, only copy conversation history up to (but not including) this index.
                         If -1, copy all history.
        """

        forked = Session(id=new_id or uuid.uuid4().hex, work_dir=self.work_dir)

        # Mark forks in session lists; avoid stacking the prefix when forking a fork.
        if self.title:
            forked.title = self.title if self.title.startswith(_FORK_TITLE_PREFIX) else _FORK_TITLE_PREFIX + self.title

        forked.sub_agent_state = None
        forked.unattended = self.unattended
        forked.model_name = self.model_name
        # A fork pins the selected model, not the source role's fallback chain.
        forked.model_config_name = self.model_config_name
        forked.model_thinking = self.model_thinking.model_copy(deep=True) if self.model_thinking is not None else None
        forked.model_effort = self.model_effort
        forked.prompt_cache_key = self.prompt_cache_key
        forked.file_tracker = {k: v.model_copy(deep=True) for k, v in self.file_tracker.items()}
        forked.file_change_summary = self.file_change_summary.model_copy(deep=True)
        forked.todos = [todo.model_copy(deep=True) for todo in self.todos]

        items = self.copy_history_prefix(until_index=until_index)
        if items:
            forked.append_history(items)
            # A fork starts a new request lineage even when it shares history.
            forked._last_request_usage = None

        return forked

    async def wait_for_flush(self) -> None:
        await self._store.wait_for_flush(self.id)
        flush = self._user_input_flush
        if flush is not None:
            await asyncio.shield(flush)
            if self._user_input_flush is not flush:
                return
            self._settle_idempotent_flushes(flush)
            self._user_input_flush = None

    def _settle_idempotent_flushes(self, target: asyncio.Future[UserInputFlushResult | None]) -> None:
        # Settle in writer order, even when callers await the receipts in reverse.
        target_index = next(
            (index for index, (flush, _) in enumerate(self._pending_idempotent_flushes) if flush is target), None
        )
        if target_index is None:
            return
        delta = 0
        for flush, expected_line_count in self._pending_idempotent_flushes[: target_index + 1]:
            # Failed prefixes are calibrated by a later successful retry.
            if flush.cancelled() or flush.exception() is not None:
                continue
            result = flush.result()
            assert result is not None
            expected_line_count += delta
            self._apply_idempotent_flush(result, expected_line_count)
            delta += result.line_count - expected_line_count
        self._pending_idempotent_flushes = [
            (flush, expected_line_count + delta)
            for flush, expected_line_count in self._pending_idempotent_flushes[target_index + 1 :]
        ]

    def _apply_idempotent_flush(self, result: UserInputFlushResult, expected_line_count: int) -> None:
        # Tail repair or a resumed partial batch can change physical lines.
        delta = result.line_count - expected_line_count
        # Ordinary messages can land between a failed prefix and its retry.
        # Match all persisted active items, including repeated equal messages.
        rows = self._store.load_history_lines(self.id)[: result.line_count]
        scanned = scan_history(rows)
        physical_lines: dict[str, deque[int]] = defaultdict(deque)
        for line, item in zip(scanned.active_lines, scanned.active, strict=True):
            physical_lines[f"{type(item).__name__}:{item.model_dump_json()}"].append(line)
        for index, item in enumerate(self.conversation_history):
            line = None
            if isinstance(item, TaskMetadataItem) and item.background_task_id is not None:
                line = result.background_task_lines.get(item.background_task_id)
            elif isinstance(item, message.UserMessage) and item.id is not None:
                line = result.user_lines.get(item.id)
            if line is not None:
                self._history_lines[index] = line
            elif lines := physical_lines.get(f"{type(item).__name__}:{item.model_dump_json()}"):
                self._history_lines[index] = lines.popleft()
            elif self._history_lines[index] >= expected_line_count:
                self._history_lines[index] += delta
        self._line_count += delta

    @classmethod
    def most_recent_session_id(cls, work_dir: Path) -> str | None:
        store = get_store_for_path(work_dir)
        latest_id: str | None = None
        latest_ts: float = -1.0
        for meta_path in store.iter_meta_files():
            data = read_json_dict(meta_path)
            if data is None:
                continue
            if data.get("sub_agent_state") is not None or data.get("parent_session_id"):
                continue
            if data.get("archived") is True:
                continue
            sid = str(data.get("id", meta_path.parent.name))
            try:
                ts = float(data.get("updated_at", 0.0))
            except (TypeError, ValueError):
                ts = meta_path.stat().st_mtime
            if ts > latest_ts:
                latest_ts = ts
                latest_id = sid
        return latest_id

    def need_step_start(self, prev_item: message.HistoryEvent | None, item: message.HistoryEvent) -> bool:
        if not isinstance(item, message.AssistantMessage):
            return False
        if prev_item is None:
            return True
        return isinstance(
            prev_item,
            (
                message.UserMessage,
                message.ToolResultMessage,
                message.DeveloperMessage,
                message.CacheHitRateEntry,
                message.FallbackModelConfigWarnEntry,
                message.SideQuestionEntry,
                message.CompactionEntry,
                message.InterruptEntry,
                message.RewindEntry,
                message.RetractEntry,
            ),
        )

    def _has_task_completed(self) -> bool:
        """Only completion evidence from the latest turn can close its replay."""
        for item in reversed(self.conversation_history):
            if isinstance(item, TaskMetadataItem) and item.background_task_id is None:
                return not item.is_partial
            if isinstance(item, message.InterruptEntry):
                return True
            if isinstance(item, message.UserMessage | message.AssistantMessage | message.ToolResultMessage):
                return False
        return False

    def get_history_item(
        self, *, emit_finish: bool = True, parent_session_id: str | None = None
    ) -> Iterable[events.ReplayEventUnion]:
        return self._replay_history(emit_finish=emit_finish, parent_session_id=parent_session_id)

    def _replay_history(
        self, *, emit_finish: bool, parent_session_id: str | None, borrowed_history: bool = False
    ) -> Iterable[events.ReplayEventUnion]:
        # Preserve each session's lifecycle order while interleaving children
        # by time. A child's whole run must not print at its launch position.
        streams: dict[str, list[tuple[float, int, events.ReplayEventUnion]]] = {}
        for index, event in enumerate(
            self._get_history_item(emit_finish=emit_finish, parent_session_id=parent_session_id)
        ):
            stream = streams.setdefault(event.session_id, [])
            floor = stream[-1][0] if stream else event.timestamp
            if not stream and isinstance(event, events.TaskStartEvent) and event.parent_session_id:
                parent_stream = streams.get(event.parent_session_id)
                if parent_stream:
                    floor = max(floor, parent_stream[-1][0])
            timestamp = max(event.timestamp, floor)
            stream.append((timestamp, index, event))
        for _, _, event in heapq.merge(*streams.values()):
            # Only events carrying mutable history data need to detach from the cache.
            if (
                borrowed_history
                and event.session_id == self.id
                and (
                    isinstance(
                        event,
                        (
                            events.CompactionEndEvent,
                            events.DeveloperMessageEvent,
                            events.TaskFileChangeSummaryEvent,
                            events.TaskMetadataEvent,
                            events.UsageEvent,
                        ),
                    )
                    or (
                        isinstance(event, events.ToolResultEvent)
                        and (event.ui_extra is not None or event.task_metadata is not None)
                    )
                    or (
                        isinstance(event, events.UserMessageEvent)
                        and any(
                            value is not None
                            for value in (event.images, event.peer_message, event.shell_tasks, event.task_response)
                        )
                    )
                )
            ):
                event = event.model_copy(deep=True)
            yield event

    def _get_history_item(
        self, *, emit_finish: bool, parent_session_id: str | None
    ) -> Iterable[events.ReplayEventUnion]:
        seen_sub_agent_sessions: set[str] = set()
        prev_item: message.HistoryEvent | None = None
        last_assistant_content: str = ""
        pending_tool_calls: dict[str, events.ToolCallEvent] = {}
        had_any_step = False
        task_finish_pending = False
        prev_step_interrupted = False
        history = self.conversation_history
        if self.parent_session_id is not None or self.sub_agent_state is not None:
            history = _fork_context_history(history)
        history_len = len(history)
        # Compaction limits the LLM context, not the visible transcript.
        # Replay all active history.
        spawn_entries = {item.session_id: item for item in history if isinstance(item, message.SpawnSubAgentEntry)}
        spawn_by_call = {
            item.call_id: spawn_entries[item.ui_extra.session_id]
            for item in history
            if isinstance(item, message.ToolResultMessage)
            and isinstance(item.ui_extra, SessionIdUIExtra)
            and item.ui_extra.session_id in spawn_entries
        }
        spawn_by_batch = {
            (entry.parent_tool_batch_id, entry.parent_tool_batch_index): entry
            for entry in spawn_entries.values()
            if entry.parent_tool_batch_id is not None and entry.parent_tool_batch_index is not None
        }
        if history_len == 0:
            # Nothing happened yet: an empty replay must not synthesize a
            # dangling TaskStartEvent — the display machine would keep the
            # spinner (and its "Loading…" status) alive forever.
            return
        yield events.TaskStartEvent(
            session_id=self.id,
            sub_agent_state=self.sub_agent_state,
            model_id=self.model_name,
            effort=self.model_effort,
            timestamp=self.created_at if self.created_at > 0 else time.time(),
            parent_session_id=parent_session_id,
        )
        msg_ts: float = 0.0

        def _flush_task_finish(timestamp: float) -> Iterable[events.TaskFinishEvent]:
            nonlocal prev_step_interrupted, last_assistant_content, task_finish_pending
            if not task_finish_pending:
                return
            if not prev_step_interrupted:
                yield events.TaskFinishEvent(
                    session_id=self.id,
                    task_result=last_assistant_content or "",
                    timestamp=timestamp,
                )
            prev_step_interrupted = False
            last_assistant_content = ""
            task_finish_pending = False

        for idx in range(history_len):
            it = history[idx]
            # Track the original message creation time
            if hasattr(it, "created_at"):
                msg_ts = it.created_at.timestamp()

            # Flush pending tool calls if current item won't consume them
            if pending_tool_calls and not isinstance(it, message.ToolResultMessage):
                yield from pending_tool_calls.values()
                pending_tool_calls.clear()

            # Emit task boundary before user message to produce inter-step separators during replay
            if isinstance(it, message.UserMessage) and it.source != "task_completion":
                # Callbacks and retry reminders can arrive inside a running turn.
                # A completed or interrupted turn can instead be woken by them.
                starts_turn = (
                    _is_user_input(it) or it.source == "bash_mode" or not task_finish_pending or prev_step_interrupted
                )
                if had_any_step and starts_turn:
                    yield from _flush_task_finish(msg_ts)
                    yield events.TaskStartEvent(
                        session_id=self.id,
                        sub_agent_state=self.sub_agent_state,
                        model_id=self.model_name,
                        effort=self.model_effort,
                        timestamp=msg_ts,
                        parent_session_id=parent_session_id,
                    )
                # A retracted turn leaves only its InterruptEntry behind; with
                # no assistant step there is no pending finish, so the flush
                # cannot consume the interrupt flag. Leaked across this turn
                # boundary it would suppress the TaskFinishEvent of a COMPLETED
                # turn — a dangling TaskStart that revives the spinner
                # ("Loading…") on every tape rebuild (resize/ctrl-o) of an
                # idle session.
                if starts_turn:
                    prev_step_interrupted = False

            if self.need_step_start(prev_item, it):
                yield events.StepStartEvent(session_id=self.id, timestamp=msg_ts)
            match it:
                case message.AssistantMessage() as am:
                    had_any_step = True
                    task_finish_pending = True
                    last_assistant_content = message.join_text_parts(am.parts)

                    # Reconstruct streaming boundaries from saved parts.
                    # This allows replay to reuse the same TUI state machine as live events.
                    thinking_open = False
                    thinking_had_content = False
                    thinking_duration_s: float | None = None
                    assistant_open = False

                    for part in am.parts:
                        if isinstance(part, message.ThinkingTextPart):
                            if assistant_open:
                                assistant_open = False
                                yield events.AssistantTextEndEvent(
                                    response_id=am.response_id, session_id=self.id, timestamp=msg_ts
                                )
                            if not thinking_open:
                                thinking_open = True
                                yield events.ThinkingStartEvent(
                                    response_id=am.response_id, session_id=self.id, timestamp=msg_ts
                                )
                            if part.text:
                                if thinking_had_content:
                                    yield events.ThinkingDeltaEvent(
                                        content="  \n  \n",
                                        response_id=am.response_id,
                                        session_id=self.id,
                                        timestamp=msg_ts,
                                    )
                                yield events.ThinkingDeltaEvent(
                                    content=part.text,
                                    response_id=am.response_id,
                                    session_id=self.id,
                                    timestamp=msg_ts,
                                )
                                thinking_had_content = True
                            if part.duration_s is not None:
                                thinking_duration_s = (thinking_duration_s or 0.0) + part.duration_s
                            continue

                        if thinking_open:
                            thinking_open = False
                            thinking_had_content = False
                            yield events.ThinkingEndEvent(
                                response_id=am.response_id,
                                session_id=self.id,
                                timestamp=msg_ts,
                                duration_s=thinking_duration_s,
                            )
                            thinking_duration_s = None

                        if isinstance(part, message.TextPart):
                            if not assistant_open:
                                assistant_open = True
                                yield events.AssistantTextStartEvent(
                                    response_id=am.response_id, session_id=self.id, timestamp=msg_ts
                                )
                            if part.text:
                                yield events.AssistantTextDeltaEvent(
                                    content=part.text,
                                    response_id=am.response_id,
                                    session_id=self.id,
                                    timestamp=msg_ts,
                                )

                    if thinking_open:
                        yield events.ThinkingEndEvent(
                            response_id=am.response_id,
                            session_id=self.id,
                            timestamp=msg_ts,
                            duration_s=thinking_duration_s,
                        )
                    if assistant_open:
                        yield events.AssistantTextEndEvent(
                            response_id=am.response_id, session_id=self.id, timestamp=msg_ts
                        )

                    agent_parts = [
                        part
                        for part in am.parts
                        if isinstance(part, message.ToolCallPart) and part.tool_name == tools.AGENT
                    ]
                    agent_indices = {part.call_id: index for index, part in enumerate(agent_parts)}
                    for part in am.parts:
                        if not isinstance(part, message.ToolCallPart):
                            continue
                        spawn = None
                        if part.tool_name == tools.AGENT:
                            batch_id = am.response_id or f"tool-step:{agent_parts[0].call_id}"
                            spawn = spawn_by_call.get(part.call_id) or spawn_by_batch.get(
                                (batch_id, agent_indices[part.call_id])
                            )
                        pending_tool_calls[part.call_id] = events.ToolCallEvent(
                            tool_call_id=part.call_id,
                            tool_name=part.tool_name,
                            arguments=part.arguments_json,
                            response_id=am.response_id,
                            session_id=self.id,
                            timestamp=msg_ts,
                            tool_batch_id=spawn.parent_tool_batch_id if spawn is not None else None,
                            tool_batch_index=spawn.parent_tool_batch_index if spawn is not None else None,
                            tool_batch_size=spawn.parent_tool_batch_size if spawn is not None else None,
                        )
                    if am.stop_reason == "aborted":
                        prev_step_interrupted = True
                        yield events.InterruptEvent(session_id=self.id, timestamp=msg_ts)
                    if am.usage is not None and am.stop_reason != "error":
                        yield events.UsageEvent(
                            session_id=self.id,
                            usage=am.usage,
                            response_id=am.response_id,
                            timestamp=msg_ts,
                        )
                case message.ToolResultMessage() as tr:
                    tool_call_event = pending_tool_calls.get(tr.call_id)
                    if tr.call_id in pending_tool_calls:
                        yield pending_tool_calls.pop(tr.call_id)
                    status = "success" if tr.status == "success" else "error"
                    # Check if this is the last tool result in the current step
                    next_item = history[idx + 1] if idx + 1 < history_len else None
                    is_last_in_step = not isinstance(next_item, message.ToolResultMessage)
                    yield events.ToolResultEvent(
                        tool_call_id=tr.call_id,
                        tool_name=str(tr.tool_name),
                        result=tr.output_text,
                        ui_extra=tr.ui_extra,
                        session_id=self.id,
                        status=status,
                        task_metadata=tr.task_metadata,
                        is_last_in_step=is_last_in_step,
                        response_id=tool_call_event.response_id if tool_call_event is not None else None,
                        timestamp=msg_ts,
                    )
                    yield from self._iter_sub_agent_history(tr, seen_sub_agent_sessions)
                case message.UserMessage() as um:
                    if um.source == "bash_mode":
                        text = message.join_text_parts(um.parts)
                        cmd = extract_xml_tag(text, "bash-input")
                        if cmd:
                            yield events.UserMessageEvent(
                                content=f"!{cmd}",
                                session_id=self.id,
                                timestamp=msg_ts,
                            )
                            yield events.BashCommandStartEvent(session_id=self.id, command=cmd, timestamp=msg_ts)
                        stdout = extract_xml_tag(text, "bash-stdout")
                        first_line, _, remaining_output = stdout.partition("\n")
                        exit_match = re.fullmatch(r"Command exited with code (-?[0-9]+)", first_line)
                        exit_code = int(exit_match[1]) if exit_match is not None else None
                        if exit_match is not None:
                            stdout = remaining_output
                        cancelled = stdout == "(command cancelled)"
                        if stdout and not cancelled:
                            yield events.BashCommandOutputDeltaEvent(
                                session_id=self.id, content=stdout, timestamp=msg_ts
                            )
                        yield events.BashCommandEndEvent(
                            session_id=self.id,
                            exit_code=exit_code,
                            cancelled=cancelled,
                            timestamp=msg_ts,
                        )
                    else:
                        images = [
                            part for part in um.parts if isinstance(part, (message.ImageURLPart, message.ImageFilePart))
                        ]
                        yield events.UserMessageEvent(
                            content=message.join_text_parts(um.parts),
                            session_id=self.id,
                            images=images or None,
                            source=um.source,
                            peer_message=um.peer_message,
                            shell_tasks=um.shell_tasks,
                            task_response=um.task_response,
                            timestamp=msg_ts,
                        )
                case TaskMetadataItem() as mt:
                    if mt.background_task_id is not None:
                        # Independent child accounting is not a parent turn boundary.
                        yield events.TaskMetadataEvent(session_id=self.id, metadata=mt, timestamp=msg_ts)
                        continue
                    yield events.TaskMetadataEvent(
                        session_id=self.id, metadata=mt, is_partial=mt.is_partial, timestamp=msg_ts
                    )
                    # The metadata item is written exactly at turn end, so the
                    # finish is settled here (matching the live metadata→finish
                    # order). Deferring it to the next boundary let a following
                    # retracted turn's InterruptEntry suppress it.
                    if not mt.is_partial:
                        yield from _flush_task_finish(msg_ts)
                case message.TaskFileChangeSummaryEntry() as summary:
                    yield events.TaskFileChangeSummaryEvent(session_id=self.id, summary=summary, timestamp=msg_ts)
                case message.DeveloperMessage() as dm:
                    yield events.DeveloperMessageEvent(session_id=self.id, item=dm, timestamp=msg_ts)
                case message.StreamErrorItem():
                    pass  # skip errors during replay
                case message.InterruptEntry() as interrupt:
                    prev_step_interrupted = True
                    yield events.InterruptEvent(
                        session_id=self.id,
                        show_notice=interrupt.show_notice,
                        timestamp=msg_ts,
                    )
                case message.RetractEntry():
                    # Already applied by rebuild_loaded_history (or the live
                    # retraction); the withdrawn turn renders as if never sent.
                    pass
                case message.RewindEntry() as be:
                    # Legacy: RewindEntry is no longer written; kept so old sessions load.
                    yield events.RewindEvent(
                        session_id=self.id,
                        checkpoint_id=be.checkpoint_id,
                        note=be.note,
                        rationale=be.rationale,
                        original_user_message=be.original_user_message,
                        messages_discarded=None,
                        timestamp=msg_ts,
                    )
                case message.CompactionEntry() as ce:
                    yield events.CompactionStartEvent(session_id=self.id, reason="threshold", timestamp=msg_ts)
                    yield events.CompactionEndEvent(
                        session_id=self.id,
                        reason="threshold",
                        aborted=False,
                        will_retry=False,
                        tokens_before=ce.tokens_before,
                        kept_from_index=ce.first_kept_index,
                        summary=ce.summary,
                        kept_items_brief=ce.kept_items_brief,
                        timestamp=msg_ts,
                    )
                case message.ForkSummaryEntry() as fs:
                    yield events.ForkSummaryEvent(
                        session_id=self.id,
                        summary=fs.summary,
                        source_message_count=fs.source_message_count,
                        tokens_before=fs.tokens_before,
                        cache_hit_rate=fs.cache_hit_rate,
                        timestamp=msg_ts,
                    )
                case message.CacheHitRateEntry() as cr:
                    yield events.CacheHitRateEvent(
                        session_id=self.id,
                        cache_hit_rate=cr.cache_hit_rate,
                        cached_tokens=cr.cached_tokens,
                        prev_step_input_tokens=cr.prev_step_input_tokens,
                        timestamp=msg_ts,
                    )
                case message.FallbackModelConfigWarnEntry() as fw:
                    yield events.FallbackModelConfigWarnEvent(
                        session_id=self.id,
                        sub_agent_type=fw.sub_agent_type,
                        from_model=fw.from_model,
                        from_provider=fw.from_provider,
                        to_model=fw.to_model,
                        to_provider=fw.to_provider,
                        reason=fw.reason,
                        execution_model=fw.execution_model,
                        timestamp=msg_ts,
                    )
                case message.AwaySummaryEntry() as aw:
                    if had_any_step:
                        yield from _flush_task_finish(msg_ts)
                    yield events.AwaySummaryEvent(session_id=self.id, text=aw.text, timestamp=msg_ts)
                case message.SideQuestionEntry() as sq:
                    yield events.SideQuestionEvent(
                        session_id=self.id,
                        question=sq.question,
                        answer=sq.answer,
                        cache_hit_rate=sq.cache_hit_rate,
                        timestamp=msg_ts,
                    )
                case message.PromptSuggestionEntry() as ps:
                    yield events.PromptSuggestionReadyEvent(session_id=self.id, text=ps.text, timestamp=msg_ts)
                case message.SpawnSubAgentEntry() as sa:
                    yield from self._iter_sub_agent_history_by_id(sa.session_id, seen_sub_agent_sessions, entry=sa)
                case message.SystemMessage():
                    pass
            prev_item = it

        # Flush any remaining pending tool calls (e.g., from aborted or incomplete sessions)
        if pending_tool_calls:
            yield from pending_tool_calls.values()
            pending_tool_calls.clear()

        if emit_finish and had_any_step and task_finish_pending:
            yield from _flush_task_finish(msg_ts)

    def _iter_sub_agent_history_by_id(
        self,
        session_id: str,
        seen_sub_agent_sessions: set[str],
        entry: message.SpawnSubAgentEntry | None = None,
    ) -> Iterable[events.ReplayEventUnion]:
        if not session_id or session_id == self.id:
            return
        if session_id in seen_sub_agent_sessions:
            return
        seen_sub_agent_sessions.add(session_id)
        # A child spawned with a work_dir override is stored under that directory's
        # project key, so replay has to load it from there.
        sub_work_dir = Path(entry.work_dir) if entry is not None and entry.work_dir else self.work_dir
        try:
            sub_session = Session.load_meta(session_id, work_dir=sub_work_dir)
            # Child forks can inherit references to agents they do not own.
            # Top-level forks and legacy children without a parent still replay.
            if self.parent_session_id is not None and sub_session.parent_session_id not in (None, self.id):
                return
            rows = sub_session._store.read_replay_history_lines(session_id)
            sub_session.conversation_history = scan_history(rows).active
        except (OSError, json.JSONDecodeError, ValueError):
            return
        if sub_session.sub_agent_state is None and entry is not None:
            # Meta no longer stores the display state; rebuild it from the
            # spawn entry, taking the prompt from the child's own history.
            sub_session.sub_agent_state = SubAgentState(
                sub_agent_type=entry.sub_agent_type,
                sub_agent_desc=entry.sub_agent_desc,
                sub_agent_prompt=_first_prompt_text(sub_session.conversation_history),
                model=entry.model,
                work_dir=entry.work_dir,
                fork_context=entry.fork_context,
                parent_tool_batch_id=entry.parent_tool_batch_id,
                parent_tool_batch_index=entry.parent_tool_batch_index,
                parent_tool_batch_size=entry.parent_tool_batch_size,
            )
        yield from sub_session._replay_history(
            emit_finish=sub_session._has_task_completed(), parent_session_id=self.id, borrowed_history=True
        )

    def _iter_sub_agent_history(
        self, tool_result: message.ToolResultMessage, seen_sub_agent_sessions: set[str]
    ) -> Iterable[events.ReplayEventUnion]:
        ui_extra = tool_result.ui_extra
        if not isinstance(ui_extra, SessionIdUIExtra):
            return
        yield from self._iter_sub_agent_history_by_id(ui_extra.session_id, seen_sub_agent_sessions)

    class SessionMetaBrief(BaseModel):
        id: str
        created_at: float
        updated_at: float
        work_dir: str
        path: str
        title: str | None = None
        user_messages: list[str] = []
        messages_count: int = -1
        model_name: str | None = None
        archived: bool = False

    @classmethod
    def list_sessions(cls, work_dir: Path) -> list[SessionMetaBrief]:
        store = get_store_for_path(work_dir)

        def _get_user_messages(session_id: str) -> list[str] | None:
            events_path = store.paths.events_file(session_id)
            try:
                lines = events_path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeError):
                return None
            history = scan_history((index, decode_jsonl_line(line)) for index, line in enumerate(lines)).active
            return [
                message.join_text_parts(item.parts)
                for item in history
                if isinstance(item, message.UserMessage)
                and _is_user_input(item)
                and message.join_text_parts(item.parts)
            ]

        def _backfill_user_messages(*, session_id: str, user_messages: list[str]) -> None:
            # Persist through the store so the write is serialized under the
            # store's meta lock (re-read + merge), avoiding a lost-update race
            # with concurrent runtime-state writes during listing.
            store.update_meta(session_id, {"user_messages": user_messages, "user_messages_filtered": True})

        items: list[Session.SessionMetaBrief] = []
        for meta_path in store.iter_meta_files():
            data = read_json_dict(meta_path)
            if data is None:
                continue
            if data.get("sub_agent_state") is not None or data.get("parent_session_id"):
                continue

            sid = str(data.get("id", meta_path.parent.name))
            created = float(data.get("created_at", meta_path.stat().st_mtime))
            updated = float(data.get("updated_at", meta_path.stat().st_mtime))
            session_work_dir = str(data.get("work_dir", ""))
            title = data.get("title") if isinstance(data.get("title"), str) else None

            user_messages_raw = data.get("user_messages")
            if (
                data.get("user_messages_filtered") is True
                and isinstance(user_messages_raw, list)
                and all(isinstance(m, str) for m in cast(list[object], user_messages_raw))
            ):
                user_messages = cast(list[str], user_messages_raw)
            else:
                rebuilt = _get_user_messages(sid)
                user_messages = rebuilt if rebuilt is not None else []
                if rebuilt is not None:
                    _backfill_user_messages(session_id=sid, user_messages=rebuilt)
            messages_count = int(data.get("messages_count", -1))
            model_name = data.get("model_name") if isinstance(data.get("model_name"), str) else None
            archived_raw = data.get("archived")
            archived = archived_raw if isinstance(archived_raw, bool) else False

            items.append(
                Session.SessionMetaBrief(
                    id=sid,
                    created_at=created,
                    updated_at=updated,
                    work_dir=session_work_dir,
                    path=str(meta_path),
                    title=title,
                    user_messages=user_messages,
                    messages_count=messages_count,
                    model_name=model_name,
                    archived=archived,
                )
            )

        items.sort(key=lambda d: d.updated_at, reverse=True)
        return items

    @classmethod
    def find_sessions_by_prefix(cls, prefix: str, work_dir: Path) -> list[str]:
        """Find main session IDs matching a prefix.

        Args:
            prefix: Session ID prefix to match.
            work_dir: Project working directory.

        Returns:
            List of matching session IDs, sorted alphabetically.
        """
        prefix = (prefix or "").strip().lower()
        if not prefix:
            return []

        store = get_store_for_path(work_dir)
        matches: set[str] = set()

        for meta_path in store.iter_meta_files():
            data = read_json_dict(meta_path)
            if data is None:
                continue
            # Exclude sub-agent sessions.
            if data.get("sub_agent_state") is not None or data.get("parent_session_id"):
                continue
            sid = str(data.get("id", meta_path.parent.name)).strip()
            if sid.lower().startswith(prefix):
                matches.add(sid)

        return sorted(matches)

    @classmethod
    def shortest_unique_prefix(cls, session_id: str, work_dir: Path, min_length: int = 4) -> str:
        """Find the shortest unique prefix for a session ID.

        Args:
            session_id: The session ID to find prefix for.
            work_dir: Project working directory.
            min_length: Minimum prefix length (default 4).

        Returns:
            The shortest prefix that uniquely identifies this session.
        """
        store = get_store_for_path(work_dir)
        other_ids: list[str] = []

        for meta_path in store.iter_meta_files():
            data = read_json_dict(meta_path)
            if data is None:
                continue
            if data.get("sub_agent_state") is not None or data.get("parent_session_id"):
                continue
            sid = str(data.get("id", meta_path.parent.name)).strip()
            if sid != session_id:
                other_ids.append(sid.lower())

        session_lower = session_id.lower()
        for length in range(min_length, len(session_id) + 1):
            prefix = session_lower[:length]
            if not any(other.startswith(prefix) for other in other_ids):
                return session_id[:length]

        return session_id
