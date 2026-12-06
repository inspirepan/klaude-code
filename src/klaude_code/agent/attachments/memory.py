from __future__ import annotations

import difflib
import hashlib
import json
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel

from klaude_code.agent.token_estimate import estimate_text_tokens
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


def get_project_memory_dirs(*, work_dir: Path) -> list[Path]:
    """Return project memory search directories from work_dir up to git root (inclusive)."""

    work_dir = work_dir.resolve()
    git_root = find_git_repo_root(work_dir=work_dir)
    resolved_git_root = git_root.resolve() if git_root is not None else None

    # Walk all intermediate directories between work_dir and git_root (monorepo support).
    # find_git_repo_root already stops at the nearest repo/worktree .git boundary.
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

    dirs: list[Path] = []
    for directory in chain:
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

    memory_dir = _resolve_consolidated_memory_dir(work_dir)
    memory_dir.mkdir(parents=True, exist_ok=True)
    return memory_dir / AUTO_MEMORY_FILE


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
_MEMORY_SUMMARY_MAX_TOKENS = 2_500
_SUMMARY_TRUNCATION_SUFFIX = "\n... (truncated)"


def _trim_summary_to_token_budget(text: str) -> str:
    """Trim consolidated summary text so even with truncation marker it stays <= 2,500 estimated tokens."""
    stripped = text.strip()
    if estimate_text_tokens(stripped) <= _MEMORY_SUMMARY_MAX_TOKENS and len(stripped) <= _MEMORY_SUMMARY_MAX_CHARS:
        return stripped
    suffix_tokens = estimate_text_tokens(_SUMMARY_TRUNCATION_SUFFIX)
    budget_tokens = max(16, _MEMORY_SUMMARY_MAX_TOKENS - suffix_tokens)
    lo = 0
    hi = min(len(stripped), _MEMORY_SUMMARY_MAX_CHARS - len(_SUMMARY_TRUNCATION_SUFFIX))
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_text_tokens(stripped[:mid]) <= budget_tokens:
            lo = mid
        else:
            hi = mid - 1
    return stripped[:lo].rstrip() + _SUMMARY_TRUNCATION_SUFFIX


def _resolve_consolidated_memory_dir(work_dir: Path) -> Path:
    base_dir = ProjectPaths.for_work_dir(work_dir).memory_dir
    canonical = str(work_dir.resolve())
    state_path = base_dir / "consolidation_state.json"
    if state_path.is_file():
        try:
            raw = json.loads(state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                owner_wd = raw.get("work_dir")
                if isinstance(owner_wd, str) and owner_wd and owner_wd != canonical:
                    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
                    return base_dir / f"ws_{digest}"
        except (OSError, ValueError):
            pass
    return base_dir


def _is_expired_generated_index(memory_dir: Path, index_path: Path) -> bool:
    """Return True when all memories expired and MEMORY.md is still the unchanged Phase-2 generated copy."""
    state_path = memory_dir / "consolidation_state.json"
    if not state_path.is_file() or not index_path.is_file():
        return False
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return False
        if raw.get("last_phase2_fingerprint") != "":
            return False
        saved_sha = raw.get("last_phase2_index_sha")
        if not isinstance(saved_sha, str) or not saved_sha:
            return False
        live_sha = hashlib.sha256(index_path.read_text(encoding="utf-8", errors="replace").encode("utf-8")).hexdigest()
        return live_sha == saved_sha
    except (OSError, ValueError):
        return False


def _load_memory_summary_file(summary_path: Path, full_memory_path: Path) -> Memory | None:
    if not summary_path.is_file():
        return None
    try:
        text = summary_path.read_text(encoding="utf-8", errors="replace").strip()
    except (PermissionError, UnicodeDecodeError, OSError):
        return None
    if not text.startswith("v1"):
        return None
    text = _trim_summary_to_token_budget(text)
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
    memory_dir = auto_path.parent
    summary_path = memory_dir / MEMORY_SUMMARY_FILE
    summary_mem = _load_memory_summary_file(summary_path, auto_path)
    if summary_mem is not None:
        memories.append(summary_mem)
        seen.add(summary_path.resolve())
        seen.add(auto_path.resolve())
    elif _is_expired_generated_index(memory_dir, auto_path):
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


def _collect_modified_memory_updates(session: Session, *, remaining_budget: int) -> tuple[list[str], list[str], int]:
    """Lazily detect on-disk changes to already-loaded memory files within the remaining session byte budget."""
    if remaining_budget <= 0:
        return [], [], 0
    cache = _session_memory_cache(session)
    updates: list[str] = []
    updated_paths: list[str] = []
    used_bytes = 0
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
            raw_new = path.read_text(encoding="utf-8", errors="replace")
            if path.name == MEMORY_SUMMARY_FILE:
                new_text = _trim_summary_to_token_budget(raw_new)
            else:
                new_text = truncate_memory_content(raw_new, path_str)
        except (PermissionError, UnicodeDecodeError, OSError):
            continue

        old_text = cache.get(str(resolved))
        update_text: str | None = None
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
                update_text = f"Updated memory file {path_str} (diff):\n```diff\n{diff_body}\n```"
        if update_text is None:
            update_text = f"Updated memory file {path_str} (full replacement):\n\n{new_text}"

        update_bytes = len(update_text.encode("utf-8"))
        if used_bytes + update_bytes > remaining_budget:
            continue

        mark_memory_loaded(session, path_str)
        cache[str(resolved)] = new_text
        updates.append(update_text)
        updated_paths.append(path_str)
        used_bytes += update_bytes

    return updates, updated_paths, used_bytes


async def memory_attachment(session: Session) -> message.DeveloperMessage | None:
    """Load global, project, and auto memory files with a session budget, plus lazy diff hot-reload."""

    content_cache = _session_memory_cache(session)
    session_bytes = _count_memory_session_bytes(session)
    if session_bytes >= MEMORY_MAX_SESSION_BYTES:
        return None

    remaining_budget = MEMORY_MAX_SESSION_BYTES - session_bytes
    updated_diffs, updated_paths, diff_bytes = _collect_modified_memory_updates(
        session, remaining_budget=remaining_budget
    )
    remaining_budget = max(0, remaining_budget - diff_bytes)

    memories: list[Memory] = []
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

    loaded_file_entries = [MemoryFileLoaded(path=memory.path) for memory in memories] + [
        MemoryFileLoaded(path=p) for p in updated_paths
    ]
    ui_items: list[DeveloperUIItem] = [MemoryLoadedUIItem(files=loaded_file_entries)] if loaded_file_entries else []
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
