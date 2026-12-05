from __future__ import annotations

import asyncio
import json
import threading
import uuid
from _thread import LockType
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from klaude_code.const import ProjectPaths
from klaude_code.log import log_debug
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.models import (
    FileChangeSummary,
    FileStatus,
    TaskMetadataItem,
    TodoItem,
)
from klaude_code.protocol.models.session_status import SessionRuntimeFacts
from klaude_code.session.codec import (
    decode_conversation_item,
    decode_jsonl_envelope,
    encode_conversation_item,
    encode_jsonl_line,
)
from klaude_code.session.history import ScanResult, scan_history
from klaude_code.session.ledger import TurnOrdinals, scan_turn_ordinals
from klaude_code.session.meta import has_queued_input, read_json_dict
from klaude_code.session.search import SearchScan, scan_search

# Meta keys owned by direct update_meta writes: a queued history batch carries
# an older snapshot, so the on-disk value wins when the batch lands.
_RUNTIME_META_KEYS = (
    "pending_follow_ups",
    "runtime",
    "follow_up_queue",  # Historical on-disk key for the steering queue.
    "headless_queued_turn",
    # Read-only compatibility keys for the unshipped WIP format.
    "headless_queued_prompt",
    "headless_queued_turn_id",
    "headless_queued_at",
)
_DELETE_WINS_META_KEYS = (
    "pending_follow_ups",
    "follow_up_queue",  # Historical on-disk key for the steering queue.
    "headless_queued_turn",
    "headless_queued_prompt",
    "headless_queued_turn_id",
    "headless_queued_at",
)


def count_file_lines(path: Path) -> int:
    """Count physical lines without decoding them.

    Matches ``enumerate(f)`` over the same file: every written line ends in
    ``\n`` (``encode_jsonl_line``) and json escapes bare CR, so counting
    newline bytes is exact. A truncated tail without a newline still counts.
    """
    total = 0
    last = b"\n"
    try:
        with path.open("rb") as f:
            while chunk := f.read(1 << 20):
                total += chunk.count(b"\n")
                last = chunk[-1:]
    except OSError:
        return 0
    return total if last == b"\n" else total + 1


def is_unused_session_directory(paths: ProjectPaths, session_id: str) -> bool:
    """Check whether a newly created session still contains only startup metadata."""
    meta = read_json_dict(paths.meta_file(session_id))
    if meta is None or meta.get("messages_count") != 0 or has_queued_input(meta):
        return False
    if any(
        meta.get(key)
        for key in (
            "user_messages",
            "background_task_ids",
            "title",
            "name",
            "todos",
            "file_tracker",
            "file_change_summary",
            "archived",
            "spawn_kind",
            "parent_session_id",
            "sub_agent_state",
        )
    ):
        return False
    return all(
        path.name == "meta.json" or (path.name == "events.jsonl" and path.stat().st_size == 0)
        for path in paths.session_dir(session_id).iterdir()
    )


def _decode_history_envelope(line: bytes, events_path: Path, line_index: int) -> dict[str, Any] | None:
    try:
        return decode_jsonl_envelope(line)
    except UnicodeDecodeError:
        log_debug(f"Invalid UTF-8 in {events_path} at line {line_index + 1}")
        return None


def _write_json_dict_atomic(path: Path, data: dict[str, Any], suffix: str) -> None:
    # Use a per-write temp name to avoid concurrent replace races.
    tmp_path = path.with_name(f"{path.stem}.{uuid.uuid4().hex}.{suffix}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp_path.replace(path)


class _WriterClosedError(RuntimeError):
    pass


class UserInputFlushResult(BaseModel):
    line_count: int
    user_lines: dict[str, int]
    background_task_lines: dict[str, int]


def _complete_flush(
    future: asyncio.Future[UserInputFlushResult | None], outcome: UserInputFlushResult | Exception | None
) -> None:
    def complete() -> None:
        if future.done():
            return
        if isinstance(outcome, Exception):
            future.set_exception(outcome)
        else:
            future.set_result(outcome)

    loop = future.get_loop()
    # A late write may finish after its loop has closed.
    with suppress(RuntimeError):
        loop.call_soon_threadsafe(complete)


@dataclass
class _WriteBatch:
    session_id: str
    items: Sequence[message.HistoryEvent]
    meta: dict[str, Any]
    done: asyncio.Future[UserInputFlushResult | None]
    deduplicate_user_inputs: bool = False
    deduplicate_background_tasks: bool = False


class JsonlSessionWriter:
    def __init__(
        self,
        paths: ProjectPaths,
        *,
        meta_lock: LockType,
        on_history_written: Callable[[str], None] | None = None,
    ) -> None:
        self._paths = paths
        self._meta_lock = meta_lock
        self._on_history_written = on_history_written
        self._queue: asyncio.Queue[_WriteBatch | None] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._closed = False
        # session_id -> (events file size, line count) after the last batch, so
        # the per-append count costs one stat instead of a full re-scan.
        self._line_counts: dict[str, tuple[int, int]] = {}

    def ensure_started(self) -> None:
        if self._closed:
            raise _WriterClosedError("writer is closed")
        if self._task is not None:
            return
        loop = asyncio.get_running_loop()
        self._task = loop.create_task(self._run())

    def enqueue(self, batch: _WriteBatch) -> None:
        if self._closed:
            raise _WriterClosedError("writer is closed")
        self.ensure_started()
        self._queue.put_nowait(batch)

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        task = self._task
        if task is None:
            return
        await self._queue.put(None)
        with suppress(asyncio.CancelledError):
            await task
        self._task = None

    async def _run(self) -> None:
        while True:
            msg = await self._queue.get()
            try:
                if msg is None:
                    return
                try:
                    await asyncio.to_thread(self._write_batch_sync, msg)
                except Exception as exc:
                    _complete_flush(msg.done, exc)
            finally:
                self._queue.task_done()

    def _write_batch_sync(self, batch: _WriteBatch) -> None:
        session_dir = self._paths.session_dir(batch.session_id)
        session_dir.mkdir(parents=True, exist_ok=True)

        events_path = self._paths.events_file(batch.session_id)
        items = batch.items
        user_lines: dict[str, int] = {}
        user_sources: dict[str, message.UserMessageSource | None] = {}
        background_task_lines: dict[str, int] = {}
        with events_path.open("a+b") as f:
            # Every append must discard a failed write's incomplete tail first.
            f.seek(0, 2)
            end = f.tell()
            while end:
                start = max(0, end - 8192)
                f.seek(start)
                chunk = f.read(end - start)
                newline = chunk.rfind(b"\n")
                if newline >= 0:
                    f.truncate(start + newline + 1)
                    break
                end = start
            else:
                f.truncate(0)
            if batch.deduplicate_user_inputs or batch.deduplicate_background_tasks:
                # Retry only missing IDs on the serialized writer.
                f.seek(0)
                for line_index, line in enumerate(f):
                    envelope = _decode_history_envelope(line, events_path, line_index)
                    if envelope is None or envelope.get("type") not in ("UserMessage", "TaskMetadataItem"):
                        continue
                    item = decode_conversation_item(envelope)
                    if isinstance(item, message.UserMessage) and item.id is not None:
                        user_lines[item.id] = line_index
                        user_sources[item.id] = item.source
                    elif isinstance(item, TaskMetadataItem) and item.background_task_id is not None:
                        background_task_lines[item.background_task_id] = line_index
        if batch.deduplicate_user_inputs:
            for item in items:
                if (
                    isinstance(item, message.UserMessage)
                    and item.id in user_sources
                    and item.source != user_sources[item.id]
                ):
                    raise ValueError(f"Input ID {item.id!r} already belongs to a different source on disk")
            items = [
                item
                for item in items
                if not isinstance(item, message.UserMessage) or item.id is None or item.id not in user_lines
            ]
        if batch.deduplicate_background_tasks:
            items = [
                item
                for item in items
                if not isinstance(item, TaskMetadataItem)
                or item.background_task_id is None
                or item.background_task_id not in background_task_lines
            ]
        line_count = self._line_count_before_append(batch.session_id, events_path)
        result: UserInputFlushResult | None = None
        if batch.deduplicate_user_inputs or batch.deduplicate_background_tasks:
            for offset, item in enumerate(items):
                if isinstance(item, message.UserMessage) and item.id is not None:
                    user_lines[item.id] = line_count + offset
                elif isinstance(item, TaskMetadataItem) and item.background_task_id is not None:
                    background_task_lines[item.background_task_id] = line_count + offset
            result = UserInputFlushResult(
                line_count=line_count + len(items), user_lines=user_lines, background_task_lines=background_task_lines
            )
        with events_path.open("a", encoding="utf-8") as f:
            for item in items:
                f.write(encode_jsonl_line(item))
            f.flush()
        line_count += len(items)
        self._remember_line_count(batch.session_id, events_path, line_count)
        if self._on_history_written is not None:
            self._on_history_written(batch.session_id)

        meta_path = self._paths.meta_file(batch.session_id)
        with self._meta_lock:
            meta = dict(batch.meta)
            if meta_path.exists():
                current_meta = read_json_dict(meta_path)
                if current_meta is not None:
                    for key in _RUNTIME_META_KEYS:
                        if key in current_meta:
                            meta[key] = current_meta[key]
                        elif key in _DELETE_WINS_META_KEYS:
                            meta.pop(key, None)
            meta = {k: v for k, v in meta.items() if v is not None}

            _write_json_dict_atomic(meta_path, meta, "w")

        _complete_flush(batch.done, result)

    def _line_count_before_append(self, session_id: str, events_path: Path) -> int:
        try:
            size = events_path.stat().st_size
        except OSError:
            return 0
        cached = self._line_counts.get(session_id)
        if cached is not None and cached[0] == size:
            return cached[1]
        return count_file_lines(events_path)

    def _remember_line_count(self, session_id: str, events_path: Path, line_count: int) -> None:
        try:
            self._line_counts[session_id] = (events_path.stat().st_size, line_count)
        except OSError:
            self._line_counts.pop(session_id, None)


@dataclass
class _HistoryCacheEntry:
    mtime_ns: int
    size: int
    # One row per physical jsonl line, in file order: (line_index, item).
    # ``None`` marks a line that failed to decode or carries an unknown type.
    rows: list[tuple[int, message.HistoryEvent | None]]


class JsonlSessionStore:
    def __init__(self, *, project_key: str) -> None:
        self._paths = ProjectPaths(project_key=project_key)
        self._meta_lock = threading.Lock()
        self._writer = JsonlSessionWriter(
            self._paths, meta_lock=self._meta_lock, on_history_written=self._invalidate_history_cache
        )
        self._last_flush: dict[str, asyncio.Future[UserInputFlushResult | None]] = {}
        # In-memory cache of decoded history keyed by session_id. Invalidated
        # when the events file's (mtime_ns, size) changes, so repeated loads of
        # an unchanged session avoid re-deserializing the whole jsonl.
        self._history_cache: dict[str, _HistoryCacheEntry] = {}
        # Ledger scan results (per-line statuses) under the same stat stamp, so
        # paging the ledger does not re-scan the whole file per request.
        self._scan_cache: dict[str, tuple[tuple[int, int] | None, ScanResult]] = {}
        # Turn/step ordinals under that same stamp: they are absolute (counted
        # from line 0), so a paging reader pays the file-wide pass once.
        self._ordinals_cache: dict[str, tuple[tuple[int, int] | None, TurnOrdinals]] = {}
        self._history_cache_lock = threading.Lock()

    @property
    def paths(self) -> ProjectPaths:
        return self._paths

    def load_meta(self, session_id: str) -> dict[str, Any] | None:
        meta_path = self._paths.meta_file(session_id)
        if not meta_path.exists():
            return None
        return read_json_dict(meta_path)

    def update_meta(self, session_id: str, updates: dict[str, Any], *, raise_on_error: bool = False) -> bool:
        meta_path = self._paths.meta_file(session_id)
        with self._meta_lock:
            if not meta_path.exists():
                return False
            data = read_json_dict(meta_path)
            if data is None:
                return False
            data.update(updates)
            data = {k: v for k, v in data.items() if v is not None}

            try:
                _write_json_dict_atomic(meta_path, data, "u")
            except OSError:
                if raise_on_error:
                    raise
                return False
            return True

    def update_meta_if_queued_id(
        self,
        session_id: str,
        *,
        expected_id: str,
        updates: dict[str, Any],
    ) -> bool:
        meta_path = self._paths.meta_file(session_id)
        with self._meta_lock:
            if not meta_path.exists():
                return False
            data = read_json_dict(meta_path)
            if data is None:
                return False
            queued = data.get("headless_queued_turn")
            current_id = queued.get("id") if isinstance(queued, dict) else data.get("headless_queued_turn_id")
            if current_id != expected_id:
                return False
            data.update(updates)
            data = {k: v for k, v in data.items() if v is not None}
            try:
                _write_json_dict_atomic(meta_path, data, "u")
            except OSError:
                return False
            return True

    def create_meta_if_missing(self, session_id: str, meta: dict[str, Any]) -> bool:
        meta_path = self._paths.meta_file(session_id)
        with self._meta_lock:
            if meta_path.exists():
                return False
            try:
                meta_path.parent.mkdir(parents=True, exist_ok=True)
                _write_json_dict_atomic(meta_path, meta, "c")
            except OSError:
                return False
            return True

    def load_history(self, session_id: str) -> list[message.HistoryEvent]:
        """Return the decoded history, using an mtime/size-keyed cache.

        The cache stores the decoded lines for an unchanged events file so
        repeated loads avoid re-reading and re-deserializing the jsonl. Items
        are deep-copied on the way out so callers may mutate their own copies
        without affecting the cache or other callers (matching the previous
        per-call decode semantics).
        """
        return [item.model_copy(deep=True) for _, item in self._cached_rows(session_id) if item is not None]

    def load_history_lines(self, session_id: str) -> list[tuple[int, message.HistoryEvent | None]]:
        """Return every physical jsonl line with its zero-based line index.

        Undecodable lines (bad UTF-8, bad JSON, unknown ``type``) yield ``None`` but keep
        their index, so line coordinates stay stable — the ledger and
        ``Session._history_lines`` both count file lines, not decoded items.
        Shares the decode cache with ``load_history``.
        """
        return [
            (line_index, item.model_copy(deep=True) if item is not None else None)
            for line_index, item in self._cached_rows(session_id)
        ]

    def load_session_history_lines(self, session_id: str) -> list[tuple[int, message.HistoryEvent | None]]:
        """Give a mutable session fresh rows on a cache miss and copies on a hit."""
        return self._cached_rows(session_id, owned=True)

    def read_replay_history_lines(self, session_id: str) -> Sequence[tuple[int, message.HistoryEvent | None]]:
        """Borrow cached rows for replay. Callers must isolate any mutable data they emit."""
        return self._cached_rows(session_id)

    def history_line_count(self, session_id: str) -> int:
        """Number of physical lines in the session's events file."""
        return len(self._cached_rows(session_id))

    def encode_history_lines(self, session_id: str, start: int, end: int) -> list[tuple[int, dict[str, Any] | None]]:
        """Re-encode a slice of physical lines to their on-disk JSON shape.

        Round-tripping through the codec (rather than copying the decoded
        models out) keeps datetimes and optional fields byte-identical to what
        ``encode_jsonl_line`` wrote, and skips the deep copy
        ``load_history_lines`` pays for callers that only serialize.
        ``None`` marks a line that failed to decode.
        """
        rows = self._cached_rows(session_id)[start:end]
        return [(line_index, encode_conversation_item(item) if item is not None else None) for line_index, item in rows]

    def scan_spawned_sub_agents(self, session_id: str) -> list[tuple[int, message.SpawnSubAgentEntry]]:
        """The sub-agent spawn rows in this session's ledger, ascending by line.

        A child session's meta records its type but never the description the
        parent gave it, so the parent's spawn rows are the only place the two
        meet. Reads the decode cache and copies only the handful of rows it
        keeps, unlike ``load_history_lines``, which deep-copies the whole file.
        """
        return [
            (line_index, item.model_copy(deep=True))
            for line_index, item in self._cached_rows(session_id)
            if isinstance(item, message.SpawnSubAgentEntry)
        ]

    def find_user_message(self, session_id: str, input_id: str) -> message.UserMessage | None:
        """Find a transport ID in raw history, including retracted inputs."""
        for _, item in self._cached_rows(session_id):
            if isinstance(item, message.UserMessage) and item.id == input_id:
                return item.model_copy(deep=True)
        return None

    def scan_history_lines(self, session_id: str) -> ScanResult:
        """Per-line ledger statuses for the whole events file, cached.

        A line's status depends on marker lines that come after it, so the scan
        always covers the whole file and callers slice the result. Cached under
        the same ``(mtime_ns, size)`` stamp as the decoded rows.
        """
        key = self._events_stat_key(session_id)
        with self._history_cache_lock:
            cached = self._scan_cache.get(session_id)
            if cached is not None and cached[0] == key:
                return cached[1]
        result = scan_history(self._cached_rows(session_id))
        with self._history_cache_lock:
            self._scan_cache[session_id] = (key, result)
        return result

    def scan_turn_ordinals(self, session_id: str) -> TurnOrdinals:
        """Per-line turn/step ordinals for the whole events file, cached.

        Ordinals count human turns from the start of the file, so a page can
        only be numbered against the whole file. Cached under the same
        ``(mtime_ns, size)`` stamp as ``scan_history_lines``, which keeps
        paging O(page) between appends.
        """
        key = self._events_stat_key(session_id)
        with self._history_cache_lock:
            cached = self._ordinals_cache.get(session_id)
            if cached is not None and cached[0] == key:
                return cached[1]
        result = scan_turn_ordinals(self._cached_rows(session_id))
        with self._history_cache_lock:
            self._ordinals_cache[session_id] = (key, result)
        return result

    def search_history(self, session_id: str, terms: Sequence[str], limit: int) -> SearchScan:
        """Lines whose searchable text contains every term, ascending by line.

        Reads the decode cache directly, so a warm session costs one pass over
        its text (~30 ms for a 20 MB / 6k-line session) and no separate index
        is kept. Undecodable lines are skipped; discarded ones are not (see
        ``session/search.py``).
        """
        return scan_search(self._cached_rows(session_id), terms, limit)

    def _events_stat_key(self, session_id: str) -> tuple[int, int] | None:
        try:
            stat = self._paths.events_file(session_id).stat()
        except OSError:
            return None
        return stat.st_mtime_ns, stat.st_size

    def _cached_rows(self, session_id: str, *, owned: bool = False) -> list[tuple[int, message.HistoryEvent | None]]:
        events_path = self._paths.events_file(session_id)
        try:
            stat = events_path.stat()
        except OSError:
            self._invalidate_history_cache(session_id)
            return []
        mtime_ns, size = stat.st_mtime_ns, stat.st_size

        with self._history_cache_lock:
            entry = self._history_cache.get(session_id)
        if entry is not None and entry.mtime_ns == mtime_ns and entry.size == size:
            if owned:
                return [(index, item.model_copy(deep=True) if item is not None else None) for index, item in entry.rows]
            return entry.rows

        rows = list(self._decode_history_lines(events_path))
        if not owned:
            with self._history_cache_lock:
                self._history_cache[session_id] = _HistoryCacheEntry(mtime_ns=mtime_ns, size=size, rows=rows)
        return rows

    def _decode_history_lines(self, events_path: Path) -> Iterable[tuple[int, message.HistoryEvent | None]]:
        try:
            with events_path.open("rb") as f:
                for line_index, line in enumerate(f):
                    envelope = _decode_history_envelope(line, events_path, line_index)
                    yield line_index, None if envelope is None else decode_conversation_item(envelope)
        except OSError:
            return

    def _invalidate_history_cache(self, session_id: str) -> None:
        with self._history_cache_lock:
            self._history_cache.pop(session_id, None)
            self._scan_cache.pop(session_id, None)
            self._ordinals_cache.pop(session_id, None)

    def append_and_flush(
        self,
        *,
        session_id: str,
        items: Sequence[message.HistoryEvent],
        meta: dict[str, Any],
        deduplicate_user_inputs: bool = False,
        deduplicate_background_tasks: bool = False,
    ) -> asyncio.Future[UserInputFlushResult | None] | None:
        if not items:
            return None
        loop = asyncio.get_running_loop()
        done: asyncio.Future[UserInputFlushResult | None] = loop.create_future()
        self._last_flush[session_id] = done
        batch = _WriteBatch(
            session_id=session_id,
            items=items,
            meta=meta,
            done=done,
            deduplicate_user_inputs=deduplicate_user_inputs,
            deduplicate_background_tasks=deduplicate_background_tasks,
        )
        self._writer.enqueue(batch)
        return done

    async def wait_for_flush(self, session_id: str) -> None:
        fut = self._last_flush.get(session_id)
        if fut is None:
            return
        await fut

    def iter_meta_files(self) -> Iterable[Path]:
        sessions_dir = self._paths.sessions_dir
        if not sessions_dir.exists():
            return []
        return sessions_dir.glob("*/meta.json")

    async def aclose(self) -> None:
        await self._writer.aclose()
        # Retrieve exceptions from pending flush futures so Python does not
        # log "Future exception was never retrieved" during shutdown.
        for fut in self._last_flush.values():
            if fut.done() and not fut.cancelled():
                with suppress(Exception):
                    fut.exception()
        self._last_flush.clear()


def build_meta_snapshot(
    *,
    session_id: str,
    work_dir: Path,
    title: str | None,
    file_tracker: dict[str, FileStatus],
    file_change_summary: FileChangeSummary,
    background_task_ids: set[str] | None = None,
    todos: list[TodoItem],
    user_messages: list[str],
    created_at: float,
    updated_at: float,
    messages_count: int,
    model_name: str | None,
    archived: bool,
    model_config_name: str | None,
    model_thinking: llm_param.Thinking | None,
    model_from_role: bool = False,
    prompt_cache_key: str | None = None,
    steering_queue: Sequence[message.QueuedUserInput] = (),
    follow_up_queue: Sequence[message.QueuedUserInput] = (),
    headless_queued_turn: message.QueuedUserInput | None = None,
    runtime: SessionRuntimeFacts | None = None,
    model_effort: str | None = None,
    name: str | None = None,
    group: str | None = None,
    agent_type: str | None = None,
    spawn_kind: str | None = None,
    unattended: bool = False,
    parent_session_id: str | None = None,
    vanilla: bool = False,
) -> dict[str, Any]:
    steering_queue_payload = [item.model_dump(mode="json", exclude_none=True) for item in steering_queue]
    # sub_agent_state is no longer persisted: sub-agent identity lives in
    # parent_session_id/agent_type, display state is rebuilt from the parent's
    # SpawnSubAgentEntry. Legacy metas keep being parsed for read compat.
    snapshot: dict[str, Any] = {
        "id": session_id,
        "work_dir": str(work_dir),
        "title": title,
        "file_tracker": {path: status.model_dump(mode="json") for path, status in file_tracker.items()},
        "file_change_summary": file_change_summary.model_dump(mode="json", exclude_defaults=True),
        "background_task_ids": sorted(background_task_ids or []),
        "todos": [todo.model_dump(mode="json", exclude_defaults=True) for todo in todos],
        # Cache user messages to avoid scanning events.jsonl during session listing.
        "user_messages": list(user_messages),
        "user_messages_filtered": True,
        "created_at": created_at,
        "updated_at": updated_at,
        "messages_count": messages_count,
        "model_name": model_name,
        "archived": archived,
        "model_config_name": model_config_name,
        "model_from_role": model_from_role,
        "model_thinking": model_thinking.model_dump(mode="json", exclude_defaults=True, exclude_none=True)
        if model_thinking
        else None,
        "model_effort": model_effort,
        "model_effort_recorded": True,
        "prompt_cache_key": prompt_cache_key,
        "follow_up_queue": steering_queue_payload or None,  # Historical on-disk key.
        "pending_follow_ups": [item.model_dump(mode="json", exclude_none=True) for item in follow_up_queue] or None,
        "headless_queued_turn": headless_queued_turn.model_dump(mode="json", exclude_none=True)
        if headless_queued_turn is not None
        else None,
        "runtime": (runtime or SessionRuntimeFacts()).model_dump(mode="json"),
        # Headless process metadata (set by `klaude run`).
        "name": name,
        "group": group,
        "agent_type": agent_type,
        "spawn_kind": spawn_kind,
        # Omit the key when it matches the spawn_kind-derived default; write it
        # only to override (headless sub-agent, or an interactive resume).
        "unattended": None if unattended == (spawn_kind == "headless") else unattended,
        "parent_session_id": parent_session_id,
        "vanilla": vanilla or None,
    }
    return {k: v for k, v in snapshot.items() if v is not None}
