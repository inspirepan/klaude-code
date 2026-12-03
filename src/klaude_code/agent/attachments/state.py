from __future__ import annotations

from pathlib import Path

from klaude_code.protocol.models import FileStatus
from klaude_code.session import Session
from klaude_code.tool import build_todo_context
from klaude_code.tool.core.context import ToolContext
from klaude_code.tool.file._read_core import hash_file_content_sha256 as compute_file_content_sha256


def build_attachment_tool_context(session: Session) -> ToolContext:
    return ToolContext(
        file_tracker=session.file_tracker,
        todo_context=build_todo_context(session),
        session_id=session.id,
        work_dir=session.work_dir,
    )


def check_tracked_file_content(path: str, status: FileStatus) -> bool | None:
    """Check for changes and refresh metadata when the content is unchanged."""
    try:
        stat = Path(path).stat()
    except OSError:
        return None
    if status.matches_stat(stat):
        return True

    if status.content_sha256 is None:
        unchanged = status.mtime_ns is None and status.mtime == stat.st_mtime
    else:
        current_sha256 = compute_file_content_sha256(path)
        if current_sha256 is None:
            return None
        unchanged = current_sha256 == status.content_sha256
    if unchanged:
        if status.mtime_ns is None:
            # Old tracker entries may have marked a truncated Read complete.
            status.invalidate_read_complete()
        status.record_stat(stat)
    return unchanged


def is_tracked_file_unchanged(session: Session, path: str) -> bool:
    status = session.file_tracker.get(path)
    return status is not None and status.content_sha256 is not None and check_tracked_file_content(path, status) is True


def mark_directory_accessed(session: Session, path: str) -> None:
    existing = session.file_tracker.get(path)
    try:
        mtime = Path(path).stat().st_mtime
    except (OSError, FileNotFoundError):
        mtime = 0.0
    session.file_tracker[path] = FileStatus(
        mtime=mtime,
        content_sha256=None,
        is_memory=existing.is_memory if existing else False,
        is_skill=existing.is_skill if existing else False,
        is_skill_listing=existing.is_skill_listing if existing else False,
        skill_attachment_source=existing.skill_attachment_source if existing else None,
        is_directory=True,
        read_complete=existing.read_complete if existing else False,
    )


def reset_attachment_loaded_flags(file_tracker: dict[str, FileStatus]) -> None:
    """Invalidate context visibility while retaining file fingerprints for Edit."""

    for path, status in list(file_tracker.items()):
        status.invalidate_read_complete()
        dynamic_skill = status.skill_attachment_source == "dynamic"
        if status.is_skill_listing or ((status.is_memory or dynamic_skill) and status.content_sha256 is None):
            del file_tracker[path]
            continue
        status.is_memory = False
        if dynamic_skill:
            status.is_skill = False
            status.skill_attachment_source = None


def is_memory_loaded(session: Session, path: str) -> bool:
    """Check if a memory file's path or content has already been loaded."""

    paths_to_check = [path]
    try:
        resolved = str(Path(path).resolve())
        if resolved != path:
            paths_to_check.append(resolved)
    except OSError:
        pass

    for checked_path in paths_to_check:
        status = session.file_tracker.get(checked_path)
        if status is None:
            continue
        if status.is_memory:
            return True
        if status.read_complete and status.mtime_ns is not None and is_tracked_file_unchanged(session, checked_path):
            return True

    loaded_hashes = {status.content_sha256 for status in session.file_tracker.values() if status.is_memory}
    loaded_hashes.discard(None)
    if not loaded_hashes:
        return False
    if compute_file_content_sha256(path) in loaded_hashes:
        mark_memory_loaded(session, path)
        return True
    return False


def mark_memory_loaded(session: Session, path: str, *, content_loaded: bool = True) -> None:
    """Mark a memory path as handled; budget-skipped content must not deduplicate other paths."""

    try:
        stat = Path(path).stat()
    except OSError:
        stat = None
    content_sha256 = compute_file_content_sha256(path) if content_loaded and stat is not None else None

    paths_to_mark = [path]
    try:
        resolved = str(Path(path).resolve())
        if resolved != path:
            paths_to_mark.append(resolved)
    except OSError:
        pass

    for marked_path in paths_to_mark:
        existing = session.file_tracker.get(marked_path)
        session.file_tracker[marked_path] = FileStatus(
            mtime=stat.st_mtime if stat is not None else 0.0,
            mtime_ns=stat.st_mtime_ns if stat is not None else None,
            ctime_ns=stat.st_ctime_ns if stat is not None else None,
            size=stat.st_size if stat is not None else None,
            content_sha256=content_sha256,
            is_memory=True,
            is_skill=existing.is_skill if existing else False,
            is_skill_listing=existing.is_skill_listing if existing else False,
            skill_attachment_source=existing.skill_attachment_source if existing else None,
            is_directory=existing.is_directory if existing else False,
            read_complete=(
                existing is not None
                and existing.read_complete
                and existing.mtime_ns is not None
                and content_sha256 is not None
                and existing.content_sha256 == content_sha256
            ),
        )
