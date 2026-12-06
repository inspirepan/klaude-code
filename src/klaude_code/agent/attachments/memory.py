from __future__ import annotations

import difflib
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

from klaude_code.const import (
    ATTACHMENT_MEMORY_MAX_BYTES_PER_FILE,
    ATTACHMENT_MEMORY_MAX_LINES,
    ProjectPaths,
    find_git_repo_root,
    project_key_from_path,
)
from klaude_code.prompts.attachments import (
    AUTO_MEMORY_HINT_TEMPLATE,
    AUTO_MEMORY_INSTRUCTION,
    DISCOVERED_MEMORY_INSTRUCTION,
    MEMORY_FILE_BYTE_TRUNCATED_TEMPLATE,
    MEMORY_FILE_TRUNCATED_TEMPLATE,
    MEMORY_HEADER,
    MEMORY_TRUNCATED_TEMPLATE,
    PROJECT_MEMORY_INSTRUCTION,
    USER_MEMORY_INSTRUCTION,
)
from klaude_code.protocol import message
from klaude_code.protocol.models import DeveloperUIExtra, DeveloperUIItem, MemoryFileLoaded, MemoryLoadedUIItem
from klaude_code.session import Session

from . import truncate_text_by_lines
from .state import check_tracked_file_content, is_memory_loaded, mark_memory_loaded

MEMORY_FILE_NAMES = ["AGENTS.override.md", "AGENTS.md", "CLAUDE.md", "AGENT.md"]

# Per-session bounded cache of the last injected text for each loaded memory file,
# used to emit compact unified diffs on zero-watcher lazy reload.
_MEMORY_CONTENT_CACHE: OrderedDict[str, dict[str, str]] = OrderedDict()
_MAX_CACHED_SESSIONS = 64


def _session_memory_cache(session: Session) -> dict[str, str]:
    cache = _MEMORY_CONTENT_CACHE.get(session.id)
    if cache is None:
        cache = {}
        _MEMORY_CONTENT_CACHE[session.id] = cache
        while len(_MEMORY_CONTENT_CACHE) > _MAX_CACHED_SESSIONS:
            _MEMORY_CONTENT_CACHE.popitem(last=False)
    else:
        _MEMORY_CONTENT_CACHE.move_to_end(session.id)
    return cache


AUTO_MEMORY_FILE = "MEMORY.md"
# Kept as module-level aliases for backwards compatibility with existing tests
# and callers. See src/klaude_code/const.py for the canonical values.
AUTO_MEMORY_MAX_LINES = ATTACHMENT_MEMORY_MAX_LINES
MEMORY_MAX_BYTES_PER_FILE = ATTACHMENT_MEMORY_MAX_BYTES_PER_FILE
MEMORY_MAX_SESSION_BYTES = 60 * 1024


class Memory(BaseModel):
    """Represents a loaded memory file."""

    path: str
    instruction: str
    content: str


def _get_memory_path(directory: Path) -> Path | None:
    for file_name in MEMORY_FILE_NAMES:
        memory_path = directory / file_name
        if memory_path.exists() and memory_path.is_file():
            return memory_path
    return None


def _fmt_memory_truncated(budget_bytes: int) -> str:
    return MEMORY_TRUNCATED_TEMPLATE.format(budget_bytes=budget_bytes)


def _fmt_auto_memory_hint(auto_memory_path: Path) -> str:
    return AUTO_MEMORY_HINT_TEMPLATE.format(auto_memory_path=auto_memory_path)


def _find_linked_worktree_main_root(worktree_root: Path) -> Path | None:
    """If ``worktree_root`` is a git linked worktree, return its main repo root."""
    git_entry = worktree_root / ".git"
    if not git_entry.is_file():
        return None
    try:
        raw = git_entry.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw.startswith("gitdir:"):
        return None
    gitdir_str = raw.split(":", 1)[1].strip()
    gitdir = Path(gitdir_str)
    gitdir = (worktree_root / gitdir).resolve() if not gitdir.is_absolute() else gitdir.resolve()
    # Standard linked worktree layout: <main_repo>/.git/worktrees/<name>
    if gitdir.parent.name == "worktrees" and gitdir.parent.parent.name == ".git":
        return gitdir.parent.parent.parent.resolve()
    return None


def get_project_memory_dirs(*, work_dir: Path) -> list[Path]:
    """Return project memory search directories from work_dir up to git root (inclusive)."""

    work_dir = work_dir.resolve()
    git_root = find_git_repo_root(work_dir=work_dir)
    resolved_git_root = git_root.resolve() if git_root is not None else None

    # Walk all intermediate directories between work_dir and git_root (monorepo support).
    chain: list[Path] = [work_dir]
    if resolved_git_root is not None and resolved_git_root != work_dir:
        try:
            _ = work_dir.relative_to(resolved_git_root)
            current = work_dir.parent
            while True:
                chain.append(current)
                if current == resolved_git_root or current == current.parent:
                    break
                current = current.parent
        except ValueError:
            chain.append(resolved_git_root)

    # Linked worktree shadowing: if worktree is nested under main repo and has
    # its own root memory file, avoid duplicating the shadowed main repo root.
    shadowed_root: Path | None = None
    if resolved_git_root is not None:
        main_root = _find_linked_worktree_main_root(resolved_git_root)
        if main_root is not None and main_root != resolved_git_root and _get_memory_path(resolved_git_root) is not None:
            shadowed_root = main_root

    dirs: list[Path] = []
    for directory in chain:
        if shadowed_root is not None and directory == shadowed_root:
            continue
        dirs.extend([directory, directory / ".claude", directory / ".agents"])

    deduped_dirs: list[Path] = []
    seen: set[Path] = set()
    for directory in dirs:
        resolved = directory.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        deduped_dirs.append(resolved)
    return deduped_dirs


def get_memory_paths(*, work_dir: Path) -> list[tuple[Path, str]]:
    """Return the preferred existing memory file in each search directory."""

    user_dirs = [Path.home() / ".claude", Path.home() / ".codex", Path.home() / ".klaude", Path.home() / ".agents"]
    project_dirs = get_project_memory_dirs(work_dir=work_dir)

    paths: list[tuple[Path, str]] = []
    for directory in user_dirs:
        if memory_path := _get_memory_path(directory):
            paths.append((memory_path, USER_MEMORY_INSTRUCTION))
    for directory in project_dirs:
        if memory_path := _get_memory_path(directory):
            paths.append((memory_path, PROJECT_MEMORY_INSTRUCTION))
    return paths


def get_existing_memory_files(*, work_dir: Path) -> dict[str, list[str]]:
    """Return existing memory file paths grouped by location (user/project)."""

    result: dict[str, list[str]] = {"user": [], "project": []}
    work_dir = work_dir.resolve()

    for memory_path, instruction in get_memory_paths(work_dir=work_dir):
        if memory_path.exists() and memory_path.is_file():
            path_str = str(memory_path)
            if instruction == PROJECT_MEMORY_INSTRUCTION:
                result["project"].append(path_str)
            else:
                result["user"].append(path_str)

    return result


def get_existing_memory_paths_by_location(*, work_dir: Path) -> dict[str, list[str]]:
    """Return existing memory file paths grouped by location for WelcomeEvent."""

    result = get_existing_memory_files(work_dir=work_dir)

    paths = ProjectPaths(project_key=project_key_from_path(work_dir))
    auto_memory_paths = (
        paths.memory_dir / AUTO_MEMORY_FILE,
        get_claude_code_auto_memory_path(work_dir),
    )
    for auto_memory_path in auto_memory_paths:
        if auto_memory_path.exists() and auto_memory_path.is_file():
            result.setdefault("project", []).append(str(auto_memory_path))

    if not any(result.values()):
        return {}
    return result


def format_memory_content(memory: Memory) -> str:
    return f"Contents of {memory.path} ({memory.instruction}):\n\n{memory.content}"


def format_memories_attachment(memories: list[Memory], include_header: bool = True) -> str:
    memories_str = "\n\n".join(format_memory_content(memory) for memory in memories)
    if include_header:
        return f"""<system-reminder>
{MEMORY_HEADER}

{memories_str}
</system-reminder>"""
    return f"<system-reminder>{memories_str}\n</system-reminder>"


def truncate_memory_content(text: str, path: str) -> str:
    """Truncate memory content to the first :data:`AUTO_MEMORY_MAX_LINES` lines.

    Mirrors Read tool behaviour: show a bounded prefix and tell the agent how
    to fetch the rest. A generous byte cap still applies as a last-resort
    guard against pathologically long single lines (e.g. minified JSON).
    """
    truncation = truncate_text_by_lines(text, max_lines=AUTO_MEMORY_MAX_LINES)
    result = truncation.text

    if len(result.encode("utf-8")) > MEMORY_MAX_BYTES_PER_FILE:
        encoded = result.encode("utf-8")[:MEMORY_MAX_BYTES_PER_FILE]
        result = encoded.decode("utf-8", errors="ignore")
        total_lines = truncation.total_lines or len(text.splitlines())
        return result + MEMORY_FILE_BYTE_TRUNCATED_TEMPLATE.format(
            max_bytes=MEMORY_MAX_BYTES_PER_FILE,
            total_lines=total_lines,
            path=path,
        )

    if truncation.truncated:
        return result + MEMORY_FILE_TRUNCATED_TEMPLATE.format(
            max_lines=AUTO_MEMORY_MAX_LINES,
            total_lines=truncation.total_lines,
            path=path,
        )
    return result


def discover_memory_files_near_paths(
    paths: list[str],
    *,
    work_dir: Path,
    is_memory_loaded: Callable[[str], bool],
    mark_memory_loaded: Callable[[str], None],
) -> list[Memory]:
    """Discover and load memory files from directories containing accessed files."""

    memories: list[Memory] = []
    work_dir = work_dir.resolve()
    seen_dirs: set[Path] = set()
    seen_resolved: set[Path] = set()

    for path_str in paths:
        path = Path(path_str)
        full_path = (work_dir / path).resolve() if not path.is_absolute() else path.resolve()
        try:
            _ = full_path.relative_to(work_dir)
        except ValueError:
            continue

        deepest_dir = full_path if full_path.is_dir() else full_path.parent
        try:
            rel_parts = deepest_dir.relative_to(work_dir).parts
        except ValueError:
            continue

        current_dir = work_dir
        for part in rel_parts:
            current_dir = current_dir / part
            if current_dir in seen_dirs:
                continue
            seen_dirs.add(current_dir)
            memory_path = _get_memory_path(current_dir)
            if memory_path is not None:
                memory_path_str = str(memory_path)
                try:
                    resolved = memory_path.resolve()
                except OSError:
                    resolved = memory_path
                if resolved in seen_resolved:
                    continue
                seen_resolved.add(resolved)
                if is_memory_loaded(memory_path_str):
                    continue
                try:
                    text = memory_path.read_text(encoding="utf-8", errors="replace")
                    text = truncate_memory_content(text, memory_path_str)
                except (PermissionError, UnicodeDecodeError, OSError):
                    continue
                mark_memory_loaded(memory_path_str)
                memories.append(
                    Memory(
                        path=memory_path_str,
                        instruction=DISCOVERED_MEMORY_INSTRUCTION,
                        content=text,
                    )
                )

    return memories


def get_auto_memory_path(work_dir: Path) -> Path:
    """Return the path to the per-project MEMORY.md (may not exist yet)."""

    paths = ProjectPaths(project_key=project_key_from_path(work_dir))
    paths.memory_dir.mkdir(parents=True, exist_ok=True)
    return paths.memory_dir / AUTO_MEMORY_FILE


def get_claude_code_auto_memory_path(work_dir: Path) -> Path:
    """Return Claude Code's per-project MEMORY.md path."""

    project_key = str(work_dir.resolve()).replace("/", "-")
    return Path.home() / ".claude" / "projects" / project_key / "memory" / AUTO_MEMORY_FILE


def _load_auto_memory_file(memory_path: Path) -> Memory | None:
    if not memory_path.exists() or not memory_path.is_file():
        return None
    try:
        text = memory_path.read_text(encoding="utf-8", errors="replace")
    except (PermissionError, UnicodeDecodeError, OSError):
        return None
    lines = text.splitlines()
    instruction = AUTO_MEMORY_INSTRUCTION
    if len(lines) > AUTO_MEMORY_MAX_LINES:
        total_lines = len(lines)
        text = "\n".join(lines[:AUTO_MEMORY_MAX_LINES])
        instruction += f" (truncated to first {AUTO_MEMORY_MAX_LINES} lines from {total_lines} total lines)"
    return Memory(path=str(memory_path), instruction=instruction, content=text)


MEMORY_SUMMARY_FILE = "memory_summary.md"
_MEMORY_SUMMARY_MAX_CHARS = 10_000


def _load_memory_summary_file(summary_path: Path, full_memory_path: Path) -> Memory | None:
    if not summary_path.is_file():
        return None
    try:
        text = summary_path.read_text(encoding="utf-8", errors="replace").strip()
    except (PermissionError, UnicodeDecodeError, OSError):
        return None
    if not text.startswith("v1"):
        return None
    if len(text) > _MEMORY_SUMMARY_MAX_CHARS:
        text = text[:_MEMORY_SUMMARY_MAX_CHARS].rstrip() + "\n... (truncated)"
    instruction = (
        f"{AUTO_MEMORY_INSTRUCTION}; consolidated cross-session summary "
        f"(full index at {full_memory_path}; cite used memories with <oai-mem-citation><rollout_ids>...</rollout_ids></oai-mem-citation>)"
    )
    return Memory(path=str(summary_path), instruction=instruction, content=text)


def load_auto_memories(work_dir: Path) -> list[Memory]:
    """Load klaude (preferring consolidated memory_summary.md when present) and Claude Code auto-memory files."""

    memories: list[Memory] = []
    seen: set[Path] = set()
    auto_path = get_auto_memory_path(work_dir)
    summary_path = auto_path.parent / MEMORY_SUMMARY_FILE
    summary_mem = _load_memory_summary_file(summary_path, auto_path)
    if summary_mem is not None:
        memories.append(summary_mem)
        seen.add(summary_path.resolve())
        seen.add(auto_path.resolve())
    for memory_path in (auto_path, get_claude_code_auto_memory_path(work_dir)):
        resolved = memory_path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        loaded = _load_auto_memory_file(memory_path)
        if loaded is not None:
            memories.append(loaded)
    return memories


def _count_memory_session_bytes(session: Session) -> int:
    total = 0
    for item in session.conversation_history:
        if isinstance(item, message.DeveloperMessage) and item.ui_extra:
            for ui_item in item.ui_extra.items:
                if isinstance(ui_item, MemoryLoadedUIItem):
                    total += sum(
                        len(part.text.encode("utf-8")) for part in item.parts if isinstance(part, message.TextPart)
                    )
                    break
    return total


def _collect_modified_memory_updates(session: Session) -> list[str]:
    """Lazily detect on-disk changes to already-loaded memory files and build compact diff/full updates."""
    cache = _session_memory_cache(session)
    updates: list[str] = []
    seen_resolved: set[Path] = set()

    for path_str, status in list(session.file_tracker.items()):
        if not status.is_memory or status.content_sha256 is None:
            continue
        path = Path(path_str)
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)

        unchanged = check_tracked_file_content(path_str, status)
        if unchanged is not False:
            continue

        try:
            new_text = truncate_memory_content(path.read_text(encoding="utf-8", errors="replace"), path_str)
        except (PermissionError, UnicodeDecodeError, OSError):
            continue

        old_text = cache.get(str(resolved))
        mark_memory_loaded(session, path_str)
        cache[str(resolved)] = new_text

        if old_text is not None:
            diff_lines = list(
                difflib.unified_diff(
                    old_text.splitlines(),
                    new_text.splitlines(),
                    fromfile=f"{path_str} (previous)",
                    tofile=f"{path_str} (updated)",
                    lineterm="",
                )
            )
            diff_body = "\n".join(diff_lines)
            if diff_body and len(diff_body) < len(new_text):
                updates.append(f"Updated memory file {path_str} (diff):\n```diff\n{diff_body}\n```")
                continue

        updates.append(f"Updated memory file {path_str} (full replacement):\n\n{new_text}")

    return updates


async def memory_attachment(session: Session) -> message.DeveloperMessage | None:
    """Load global, project, and auto memory files with a session budget, plus lazy diff hot-reload."""

    updated_diffs = _collect_modified_memory_updates(session)
    content_cache = _session_memory_cache(session)

    session_bytes = _count_memory_session_bytes(session)
    if session_bytes >= MEMORY_MAX_SESSION_BYTES:
        if updated_diffs:
            return message.DeveloperMessage(
                parts=message.text_parts_from_str(
                    f"<system-reminder>\n{'\n\n'.join(updated_diffs)}\n</system-reminder>"
                ),
                attachment_position="prepend",
            )
        return None

    memories: list[Memory] = []
    remaining_budget = MEMORY_MAX_SESSION_BYTES - session_bytes
    for memory_path, instruction in get_memory_paths(work_dir=session.work_dir):
        path_str = str(memory_path)
        if not (memory_path.exists() and memory_path.is_file()) or is_memory_loaded(session, path_str):
            continue
        try:
            text = truncate_memory_content(memory_path.read_text(encoding="utf-8", errors="replace"), path_str)
            text_bytes = len(text.encode("utf-8"))
            if text_bytes > remaining_budget:
                if remaining_budget > 256:
                    text = text.encode("utf-8")[:remaining_budget].decode("utf-8", errors="ignore")
                    text += _fmt_memory_truncated(MEMORY_MAX_SESSION_BYTES)
                    text_bytes = len(text.encode("utf-8"))
                else:
                    mark_memory_loaded(session, path_str, content_loaded=False)
                    continue
            remaining_budget -= text_bytes
            mark_memory_loaded(session, path_str)
            content_cache[str(memory_path.resolve())] = text
            memories.append(Memory(path=path_str, instruction=instruction, content=text))
        except (PermissionError, UnicodeDecodeError, OSError):
            continue

    auto_memory_hint = ""
    auto_memories = load_auto_memories(session.work_dir)
    if auto_memories:
        for auto_memory in auto_memories:
            if is_memory_loaded(session, auto_memory.path):
                continue
            auto_memory_content = truncate_memory_content(auto_memory.content, auto_memory.path)
            auto_memory_bytes = len(auto_memory_content.encode("utf-8"))
            if auto_memory_bytes <= remaining_budget:
                remaining_budget -= auto_memory_bytes
                mark_memory_loaded(session, auto_memory.path)
                content_cache[str(Path(auto_memory.path).resolve())] = auto_memory_content
                memories.append(
                    Memory(path=auto_memory.path, instruction=auto_memory.instruction, content=auto_memory_content)
                )
            else:
                mark_memory_loaded(session, auto_memory.path, content_loaded=False)
    else:
        auto_memory_path = get_auto_memory_path(session.work_dir)
        path_str = str(auto_memory_path)
        if not is_memory_loaded(session, path_str):
            mark_memory_loaded(session, path_str)
            auto_memory_hint = _fmt_auto_memory_hint(auto_memory_path)

    if not memories and not auto_memory_hint and not updated_diffs:
        return None

    ui_items: list[DeveloperUIItem] = (
        [MemoryLoadedUIItem(files=[MemoryFileLoaded(path=memory.path) for memory in memories])] if memories else []
    )
    content_text = format_memories_attachment(memories, include_header=True) if memories else ""
    extra_sections: list[str] = []
    if updated_diffs:
        extra_sections.extend(updated_diffs)
    if auto_memory_hint:
        extra_sections.append(auto_memory_hint)
    if extra_sections:
        joined = "\n\n".join(extra_sections)
        if content_text:
            content_text = content_text.replace("</system-reminder>", f"\n\n{joined}\n</system-reminder>")
        else:
            content_text = f"<system-reminder>{joined}\n</system-reminder>"
    return message.DeveloperMessage(
        parts=message.text_parts_from_str(content_text),
        attachment_position="prepend",
        ui_extra=DeveloperUIExtra(items=ui_items),
    )


async def last_path_memory_attachment(session: Session) -> message.DeveloperMessage | None:
    """Load memory files discovered near recently accessed paths."""

    if not session.file_tracker:
        return None

    memories = discover_memory_files_near_paths(
        list(session.file_tracker.keys()),
        work_dir=session.work_dir,
        is_memory_loaded=lambda path: is_memory_loaded(session, path),
        mark_memory_loaded=lambda path: mark_memory_loaded(session, path),
    )
    if not memories:
        return None

    return message.DeveloperMessage(
        parts=message.text_parts_from_str(format_memories_attachment(memories, include_header=False)),
        attachment_position="prepend",
        ui_extra=DeveloperUIExtra(
            items=[MemoryLoadedUIItem(files=[MemoryFileLoaded(path=memory.path) for memory in memories])]
        ),
    )
