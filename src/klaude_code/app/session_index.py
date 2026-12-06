from __future__ import annotations

import contextlib
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, cast

from klaude_code.protocol.models.session_status import SessionRuntimeFacts
from klaude_code.session.meta import meta_is_unattended, parse_runtime_facts, parse_session_timestamp, read_json_dict

type TodoSummary = dict[str, str]
type FileChangeSummary = dict[str, list[str] | int | dict[str, dict[str, int]]]


def _iter_meta_files(home: Path) -> list[Path]:
    projects_dir = home / ".klaude" / "projects"
    if not projects_dir.exists():
        return []
    return list(projects_dir.glob("*/sessions/*/meta.json"))


@dataclass(frozen=True)
class SessionSummary:
    id: str
    created_at: float
    updated_at: float
    work_dir: str
    title: str | None
    user_messages: list[str]
    messages_count: int
    model_name: str | None
    archived: bool
    todos: list[TodoSummary]
    file_change_summary: FileChangeSummary
    name: str | None = None
    group: str | None = None
    agent_type: str | None = None
    spawn_kind: str | None = None
    unattended: bool = False
    model_config_name: str | None = None
    parent_session_id: str | None = None
    runtime: SessionRuntimeFacts | None = None


def load_session_summary_from_meta(data: dict[str, Any], *, fallback_session_id: str) -> SessionSummary | None:
    # Legacy sub-agent sessions (pre Phase 5) carry sub_agent_state but no
    # parent link; they cannot be surfaced in a tree, so keep them hidden.
    if data.get("sub_agent_state") is not None and not data.get("parent_session_id"):
        return None
    if data.get("deleted_at") is not None:
        return None

    sid = str(data.get("id", fallback_session_id))
    created_at = parse_session_timestamp(data.get("created_at"), fallback=time.time())
    updated_at = parse_session_timestamp(data.get("updated_at"), fallback=created_at)
    title = data.get("title") if isinstance(data.get("title"), str) else None

    user_messages_raw = data.get("user_messages")
    user_messages: list[str] = []
    if isinstance(user_messages_raw, list):
        for user_message in cast(list[Any], user_messages_raw):
            if isinstance(user_message, str):
                user_messages.append(user_message)

    try:
        messages_count = int(data.get("messages_count", -1))
    except (TypeError, ValueError):
        messages_count = -1

    model_name = data.get("model_name") if isinstance(data.get("model_name"), str) else None
    work_dir = str(data.get("work_dir", ""))
    archived_raw = data.get("archived")
    archived = archived_raw if isinstance(archived_raw, bool) else False

    todos_raw = data.get("todos")
    todos: list[TodoSummary] = []
    if isinstance(todos_raw, list):
        for todo_raw in cast(list[Any], todos_raw):
            if not isinstance(todo_raw, dict):
                continue
            todo_dict = cast(dict[str, Any], todo_raw)
            content = todo_dict.get("content")
            status = todo_dict.get("status")
            if isinstance(content, str) and isinstance(status, str):
                todos.append({"content": content, "status": status})

    file_change_summary_raw = data.get("file_change_summary")
    raw_summary = cast(dict[str, Any], file_change_summary_raw) if isinstance(file_change_summary_raw, dict) else {}
    try:
        diff_lines_added = int(raw_summary.get("diff_lines_added", 0) or 0)
    except (TypeError, ValueError):
        diff_lines_added = 0
    try:
        diff_lines_removed = int(raw_summary.get("diff_lines_removed", 0) or 0)
    except (TypeError, ValueError):
        diff_lines_removed = 0
    created_files_raw = raw_summary.get("created_files")
    edited_files_raw = raw_summary.get("edited_files")
    deleted_files_raw = raw_summary.get("deleted_files")
    created_files = (
        [item for item in cast(list[Any], created_files_raw) if isinstance(item, str)]
        if isinstance(created_files_raw, list)
        else []
    )
    edited_files = (
        [item for item in cast(list[Any], edited_files_raw) if isinstance(item, str)]
        if isinstance(edited_files_raw, list)
        else []
    )
    deleted_files = (
        [item for item in cast(list[Any], deleted_files_raw) if isinstance(item, str)]
        if isinstance(deleted_files_raw, list)
        else []
    )
    file_diffs_raw = raw_summary.get("file_diffs")
    file_diffs: dict[str, dict[str, int]] = {}
    if isinstance(file_diffs_raw, dict):
        for fpath, fstats in cast(dict[str, Any], file_diffs_raw).items():
            if isinstance(fstats, dict):
                fstats_dict = cast(dict[str, Any], fstats)
                with contextlib.suppress(TypeError, ValueError):
                    file_diffs[fpath] = {
                        "added": int(fstats_dict.get("added", 0) or 0),
                        "removed": int(fstats_dict.get("removed", 0) or 0),
                    }
    file_change_summary: FileChangeSummary = {
        "created_files": created_files,
        "edited_files": edited_files,
        "deleted_files": deleted_files,
        "diff_lines_added": diff_lines_added,
        "diff_lines_removed": diff_lines_removed,
        "file_diffs": file_diffs,
    }

    def _optional_str(key: str) -> str | None:
        value = data.get(key)
        return value if isinstance(value, str) and value else None

    return SessionSummary(
        id=sid,
        created_at=created_at,
        updated_at=updated_at,
        work_dir=work_dir,
        title=title,
        user_messages=user_messages,
        messages_count=messages_count,
        model_name=model_name,
        archived=archived,
        todos=todos,
        file_change_summary=file_change_summary,
        name=_optional_str("name"),
        group=_optional_str("group"),
        agent_type=_optional_str("agent_type"),
        spawn_kind=_optional_str("spawn_kind"),
        unattended=meta_is_unattended(data),
        model_config_name=_optional_str("model_config_name"),
        parent_session_id=_optional_str("parent_session_id"),
        runtime=parse_runtime_facts(data),
    )


@dataclass(frozen=True)
class _CachedSummary:
    dev: int
    ino: int
    ctime_ns: int
    mtime_ns: int
    size: int
    summary: SessionSummary | None


class SessionIndex:
    def __init__(self, *, home: Path) -> None:
        self._home = home
        self._lock = threading.Lock()
        self._reload_lock = threading.Lock()
        self._sessions_by_id: dict[str, SessionSummary] = {}
        self._meta_cache: dict[Path, _CachedSummary] = {}
        self.reload()

    def reload(self) -> None:
        with self._reload_lock:
            cache: dict[Path, _CachedSummary] = {}
            sessions: dict[str, SessionSummary] = {}
            for meta_path in _iter_meta_files(self._home):
                try:
                    stat = meta_path.stat()
                except OSError:
                    continue
                cached = self._meta_cache.get(meta_path)
                if (
                    cached is None
                    or cached.dev != stat.st_dev
                    or cached.ino != stat.st_ino
                    or cached.ctime_ns != stat.st_ctime_ns
                    or cached.mtime_ns != stat.st_mtime_ns
                    or cached.size != stat.st_size
                ):
                    data = read_json_dict(meta_path)
                    if data is None:
                        continue
                    summary = load_session_summary_from_meta(data, fallback_session_id=meta_path.parent.name)
                    cached = _CachedSummary(
                        stat.st_dev,
                        stat.st_ino,
                        stat.st_ctime_ns,
                        stat.st_mtime_ns,
                        stat.st_size,
                        summary,
                    )
                cache[meta_path] = cached
                if cached.summary is not None:
                    sessions[cached.summary.id] = cached.summary
            self._meta_cache = cache
            with self._lock:
                self._sessions_by_id = sessions

    def list_all(self) -> list[SessionSummary]:
        with self._lock:
            return list(self._sessions_by_id.values())

    def get(self, session_id: str) -> SessionSummary | None:
        with self._lock:
            return self._sessions_by_id.get(session_id)


def resolve_session_work_dir_fast(index: SessionIndex | None, home: Path, session_id: str) -> Path | None:
    """Index-first work_dir lookup.

    The index answers from memory; the scan stays as a fallback for metas it hides
    (legacy sub-agent sessions without a parent link).
    """
    if index is not None:
        summary = index.get(session_id)
        if summary is not None and summary.work_dir:
            return Path(summary.work_dir)
    return resolve_session_work_dir(home, session_id)


def resolve_session_work_dir(home: Path, session_id: str) -> Path | None:
    if session_id and Path(session_id).name == session_id and session_id != "..":
        projects = home / ".klaude" / "projects"
        for sessions_dir in projects.glob("*/sessions"):
            data = read_json_dict(sessions_dir / session_id / "meta.json")
            if data is not None and data.get("deleted_at") is None and str(data.get("id", session_id)) == session_id:
                work_dir = data.get("work_dir")
                if isinstance(work_dir, str) and work_dir:
                    return Path(work_dir)

    # Legacy metadata may use a different ID than its directory name.
    for meta_path in _iter_meta_files(home):
        data = read_json_dict(meta_path)
        if data is None:
            continue
        if data.get("deleted_at") is not None:
            continue
        sid = str(data.get("id", meta_path.parent.name))
        if sid != session_id:
            continue
        work_dir = data.get("work_dir")
        if not isinstance(work_dir, str) or not work_dir:
            return None
        return Path(work_dir)
    return None


class SessionTargetError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        kind: Literal["empty", "not_found", "ambiguous"] = "not_found",
        candidates: list[str] | None = None,
    ) -> None:
        super().__init__(message)
        self.kind = kind
        self.candidates: list[str] = list(candidates) if candidates else []


def resolve_session_target(summaries: list[SessionSummary], target: str) -> SessionSummary:
    needle = target.strip()
    if not needle:
        raise SessionTargetError("empty target", kind="empty")
    exact = [item for item in summaries if item.id == needle]
    named = [item for item in summaries if item.name == needle]
    matches = exact or named or [item for item in summaries if item.id.lower().startswith(needle.lower())]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise SessionTargetError(f"no session matches target '{target}'", kind="not_found")
    raise SessionTargetError(
        f"ambiguous target '{target}'",
        kind="ambiguous",
        candidates=[item.id for item in matches],
    )
