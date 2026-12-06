from __future__ import annotations

import html
import json
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal, cast

from klaude_code.const import ATTACHMENT_SKILL_MAX_LINES
from klaude_code.prompts.attachments import (
    AVAILABLE_SKILLS_ADDED_TEMPLATE,
    AVAILABLE_SKILLS_TEMPLATE,
    DYNAMIC_AVAILABLE_SKILLS_TEMPLATE,
    SKILL_ALREADY_IN_CONTEXT_TEMPLATE,
    SKILL_BLOCK_TEMPLATE,
    SKILL_CONTENT_TRUNCATED_TEMPLATE,
    SKILL_DISCOVERED_PREFACE_TEMPLATE,
    SKILL_EXPLICIT_PREFACE_TEMPLATE,
)
from klaude_code.protocol import message, tools
from klaude_code.protocol.models import (
    DeveloperUIExtra,
    DeveloperUIItem,
    FileStatus,
    SkillActivatedUIItem,
    SkillDiscoveredUIItem,
    SkillListingUIItem,
)
from klaude_code.session import Session
from klaude_code.skill.loader import (
    Skill,
    SkillLoader,
    discover_skills_near_paths,
    extract_skill_listing_paths_from_xml,
)
from klaude_code.tool.file.fs import hash_text_sha256, open_text

from . import truncate_text_by_lines
from .collection import get_attachment_user_messages, should_refresh_user_input_attachments
from .state import is_tracked_file_unchanged

# Match /skill:xxx or //skill:xxx inline (at start of line or after whitespace).
SLASH_SKILL_PATTERN = re.compile(r"(?:^|\s)(?://|/)skill:(?P<skill>[^\s/]+)(?=\s|$)")
# Keep the persisted key so existing session trackers remain compatible.
SKILL_LISTING_MARKER_NAME = ".klaude-system-skill-listing"
_SKILL_DESCRIPTION_PATTERNS = (
    re.compile(r'<skill\s[^>]*?name="([^"]*)"[^>]*>(.*?)</skill>', re.DOTALL),
    re.compile(r"<skill>\s*<name>(.*?)</name>\s*<description>(.*?)</description>", re.DOTALL),
)

type SkillMetadata = tuple[str, str | None]


def _fmt_skill_block(
    skill_name: str,
    skill_path: Path,
    base_dir: Path,
    skill_content: str,
    *,
    explicit: bool,
) -> str:
    if explicit:
        preface = SKILL_EXPLICIT_PREFACE_TEMPLATE.format(skill_name=skill_name)
    else:
        preface = SKILL_DISCOVERED_PREFACE_TEMPLATE.format(skill_name=skill_name)
    return SKILL_BLOCK_TEMPLATE.format(
        preface=preface,
        skill_name=skill_name,
        skill_path=skill_path,
        base_dir=base_dir,
        skill_content=skill_content,
    )


def _fmt_dynamic_available_skills(skills_xml: str) -> str:
    return DYNAMIC_AVAILABLE_SKILLS_TEMPLATE.format(skills_xml=skills_xml)


def _fmt_available_skills(skills_xml: str) -> str:
    return AVAILABLE_SKILLS_TEMPLATE.format(skills_xml=skills_xml)


def _fmt_available_skills_added(skills_xml: str) -> str:
    return AVAILABLE_SKILLS_ADDED_TEMPLATE.format(skills_xml=skills_xml)


def _fmt_skill_already_in_context(skill_name: str, path: str, read_tool_name: str) -> str:
    return SKILL_ALREADY_IN_CONTEXT_TEMPLATE.format(
        skill_name=skill_name,
        path=path,
        read_tool_name=read_tool_name,
    )


def get_skills_from_user_input(session: Session) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in get_attachment_user_messages(session):
        content = message.join_text_parts(item.parts)
        for match in SLASH_SKILL_PATTERN.finditer(content):
            name = match.group("skill")
            if name not in seen:
                seen.add(name)
                result.append(name)
    return result


def _get_dynamic_skills_for_session(session: Session) -> list[Skill]:
    if not session.file_tracker:
        return []
    return discover_skills_near_paths(session.file_tracker.keys(), work_dir=session.work_dir)


def find_dynamic_skill(session: Session, name: str, *, allow_short_fallback: bool = False) -> Skill | None:
    dynamic_skills = _get_dynamic_skills_for_session(session)
    by_name = {skill.name: skill for skill in dynamic_skills}

    skill = by_name.get(name)
    if skill is not None:
        return skill
    if allow_short_fallback and ":" in name:
        return by_name.get(name.split(":")[-1])
    return None


def get_static_skill_loader_for_session(session: Session) -> SkillLoader:
    loader = SkillLoader()
    loader.discover_skills(work_dir=session.work_dir)
    return loader


def resolve_skill_for_input(session: Session, skill_name: str) -> Skill | None:
    dynamic_exact = find_dynamic_skill(session, skill_name)
    if dynamic_exact is not None:
        return dynamic_exact

    static_loader = get_static_skill_loader_for_session(session)
    static_exact = static_loader.loaded_skills.get(skill_name)
    if static_exact is not None:
        return static_exact

    if ":" in skill_name:
        dynamic_short = find_dynamic_skill(session, skill_name, allow_short_fallback=True)
        if dynamic_short is not None:
            return dynamic_short
        return static_loader.get_skill(skill_name.split(":")[-1])

    return static_loader.get_skill(skill_name)


def _read_skill_content(skill: Skill) -> str | None:
    if not skill.skill_path.exists() or not skill.skill_path.is_file():
        return None
    with open_text(str(skill.skill_path)) as file:
        content = file.read()
    return content or None


def _render_skill_inline_content(raw_content: str, skill: Skill) -> str:
    """Cap inlined SKILL.md for the <system-reminder> block.

    Mirrors Read tool behaviour: keep the first ``ATTACHMENT_SKILL_MAX_LINES``
    lines and tell the agent how to fetch the rest. Returning the raw content
    unchanged when it fits preserves the existing behaviour for small skills.

    The raw content (not the rendered/truncated version) should still be used
    when computing the skill's file-tracker sha256; otherwise a truncated skill
    would be re-classified as "changed" on every step.
    """
    truncation = truncate_text_by_lines(raw_content, max_lines=ATTACHMENT_SKILL_MAX_LINES)
    if not truncation.truncated:
        return truncation.text
    return truncation.text + SKILL_CONTENT_TRUNCATED_TEMPLATE.format(
        max_lines=ATTACHMENT_SKILL_MAX_LINES,
        total_lines=truncation.total_lines,
        path=str(skill.skill_path),
    )


def _mark_skill_loaded(session: Session, path: str, content: str, *, source: Literal["dynamic", "explicit"]) -> None:
    existing = session.file_tracker.get(path)
    try:
        stat = Path(path).stat()
    except OSError:
        stat = None
    sha = hash_text_sha256(content)
    same_content = existing is not None and existing.content_sha256 == sha
    session.file_tracker[path] = FileStatus(
        mtime=stat.st_mtime if stat is not None else 0.0,
        mtime_ns=stat.st_mtime_ns if stat is not None else None,
        ctime_ns=stat.st_ctime_ns if stat is not None else None,
        size=stat.st_size if stat is not None else None,
        content_sha256=sha,
        is_memory=existing.is_memory if existing else False,
        is_skill=True,
        is_skill_listing=existing.is_skill_listing if existing else False,
        skill_attachment_source=source,
        is_directory=existing.is_directory if existing else False,
        read_complete=(
            existing is not None and same_content and existing.mtime_ns is not None and existing.read_complete
        ),
    )


def _get_loaded_skill_paths_by_name(session: Session, *, dynamic_only: bool) -> dict[str, str]:
    loader = SkillLoader()
    result: dict[str, str] = {}
    for path, status in session.file_tracker.items():
        if not status.is_skill:
            continue
        if dynamic_only and status.skill_attachment_source != "dynamic":
            continue
        skill = loader.load_skill(Path(path), location="project")
        if skill is None:
            continue
        result[skill.name] = path
    return result


_MAX_COMPANION_FILES = 10
_MAX_COMPANION_DIRS_VISITED = 200
_SKIPPED_COMPANION_DIRS = frozenset({"node_modules", "__pycache__", ".git", ".venv", "venv"})


def _sample_companion_files(
    skill: Skill,
    *,
    work_dir: Path | None = None,
    limit: int = _MAX_COMPANION_FILES,
) -> list[str]:
    """List up to ``limit`` non-hidden companion files inside a skill's own directory using bounded traversal."""
    try:
        resolved_base = skill.base_dir.resolve()
        if work_dir is not None and resolved_base == work_dir.resolve():
            return []
        resolved_skill = skill.skill_path.resolve()
    except OSError:
        return []
    files: list[str] = []
    dirs_visited = 0
    try:
        for root, dirnames, filenames in os.walk(resolved_base, followlinks=False):
            dirs_visited += 1
            if dirs_visited > _MAX_COMPANION_DIRS_VISITED:
                break
            dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in _SKIPPED_COMPANION_DIRS)
            root_path = Path(root)
            for fname in sorted(filenames):
                if fname.startswith("."):
                    continue
                candidate = root_path / fname
                try:
                    if candidate.resolve() == resolved_skill:
                        continue
                    rel = candidate.relative_to(resolved_base)
                except (OSError, ValueError):
                    continue
                files.append(str(rel))
                if len(files) >= limit:
                    return files
    except OSError:
        return []
    return files


def _format_skill_block_str(
    skill: Skill,
    skill_content: str,
    *,
    explicit: bool,
    work_dir: Path | None = None,
) -> str:
    rendered = _render_skill_inline_content(skill_content, skill)
    if explicit:
        companions = _sample_companion_files(skill, work_dir=work_dir)
        if companions:
            listing = "\n".join(f"- {item}" for item in companions)
            rendered = f"{rendered.rstrip()}\n\n<companion-files>\n{listing}\n</companion-files>"
    return _fmt_skill_block(
        skill_name=skill.name,
        skill_path=skill.skill_path,
        base_dir=skill.base_dir,
        skill_content=rendered,
        explicit=explicit,
    )


def _is_skill_content_already_in_context(session: Session, path: str) -> bool:
    status = session.file_tracker.get(path)
    if status is None:
        return False
    if not (status.read_complete and status.mtime_ns is not None) and status.skill_attachment_source != "explicit":
        return False
    return is_tracked_file_unchanged(session, path)


def _build_skills_xml(skills: Sequence[Skill], *, context_limit: int | None = None) -> str:
    loader = SkillLoader()
    loader.loaded_skills = {skill.name: skill for skill in _sort_skills_for_listing(skills)}
    return loader.get_skills_xml(context_limit=context_limit).rstrip()


def _format_dynamic_available_skills_str(skills: list[Skill], *, context_limit: int | None = None) -> str:
    return _fmt_dynamic_available_skills(_build_skills_xml(skills, context_limit=context_limit))


def format_available_skills_str(skills: list[Skill], *, context_limit: int | None = None) -> str:
    return _fmt_available_skills(_build_skills_xml(skills, context_limit=context_limit))


def _sort_skills_for_listing(skills: Sequence[Skill]) -> list[Skill]:
    location_order = {"project": 0, "user": 1}
    return sorted(skills, key=lambda skill: (location_order.get(skill.location, 3), skill.name))


def _get_skill_listing_marker_path(session: Session) -> str:
    return str((session.work_dir / SKILL_LISTING_MARKER_NAME).resolve())


def _extract_skill_listing(
    message_item: message.DeveloperMessage,
) -> tuple[dict[str, SkillMetadata], list[SkillListingUIItem]] | None:
    if message_item.ui_extra is None:
        return None

    listing_items = [item for item in message_item.ui_extra.items if isinstance(item, SkillListingUIItem)]
    if not listing_items:
        return None

    listed_names = {name for item in listing_items for name in item.names}
    text = message.join_text_parts(message_item.parts)
    parsed_paths = extract_skill_listing_paths_from_xml(text)
    descriptions = {
        html.unescape(name): html.unescape(description).replace("\n", " ").strip()
        for pattern in _SKILL_DESCRIPTION_PATTERNS
        for name, description in pattern.findall(text)
    }
    inventory = {name: (path, descriptions.get(name)) for name, path in parsed_paths.items() if name in listed_names}
    return inventory, listing_items


def _restore_skill_inventory_from_history(session: Session) -> dict[str, SkillMetadata] | None:
    inventory: dict[str, SkillMetadata] | None = None
    for item in session.conversation_history:
        if not isinstance(item, message.DeveloperMessage):
            continue
        extracted = _extract_skill_listing(item)
        if extracted is None:
            continue

        listed, listing_items = extracted
        if inventory is not None and any(item.incremental for item in listing_items):
            for listing in listing_items:
                # Older deltas listed removed names without corresponding XML entries.
                removed = listing.removed_names or (set(listing.names) - listed.keys())
                for name in removed:
                    inventory.pop(name, None)
            inventory.update(listed)
        else:
            inventory = listed
    return inventory


def _load_cached_skill_listing_paths(cached_content: str | None) -> dict[str, str] | None:
    if not cached_content:
        return None
    try:
        loaded = json.loads(cached_content)
    except json.JSONDecodeError:
        return None
    if not isinstance(loaded, dict):
        return None

    loaded_dict = cast(dict[object, object], loaded)
    return {str(name): str(path) for name, path in loaded_dict.items()}


def _get_skill_inventory(session: Session) -> dict[str, SkillMetadata] | None:
    status = session.file_tracker.get(_get_skill_listing_marker_path(session))
    if status is None or not status.is_skill_listing:
        return None
    paths = status.skill_listing_paths_by_name
    descriptions = status.skill_listing_descriptions_by_name
    if paths is not None and descriptions is not None:
        return {name: (path, descriptions.get(name)) for name, path in paths.items()}

    history = _restore_skill_inventory_from_history(session)
    if paths is None:
        paths = _load_cached_skill_listing_paths(status.cached_content)
    if paths is None:
        return history
    inventory: dict[str, SkillMetadata] = {}
    for name, path in paths.items():
        historical_path, description = (history or {}).get(name, (path, None))
        inventory[name] = (path, description if historical_path == path else None)
    return inventory


def _mark_skill_listing_loaded(session: Session, inventory: dict[str, tuple[str, str]]) -> None:
    marker_path = _get_skill_listing_marker_path(session)
    existing = session.file_tracker.get(marker_path)
    serialized_state = json.dumps(inventory, sort_keys=True)
    session.file_tracker[marker_path] = FileStatus(
        mtime=0.0,
        content_sha256=hash_text_sha256(serialized_state),
        is_memory=existing.is_memory if existing else False,
        is_skill=existing.is_skill if existing else False,
        is_skill_listing=True,
        skill_listing_paths_by_name={name: path for name, (path, _) in inventory.items()},
        skill_listing_descriptions_by_name={name: description for name, (_, description) in inventory.items()},
        skill_attachment_source=existing.skill_attachment_source if existing else None,
        is_directory=existing.is_directory if existing else False,
        read_complete=existing.read_complete if existing else False,
    )


def get_available_skills_for_session(session: Session) -> list[Skill]:
    loader = SkillLoader()
    loader.discover_skills(work_dir=session.work_dir)
    return list(loader.loaded_skills.values())


def _collect_skill_blocks(session: Session, skills: list[Skill], *, explicit: bool) -> tuple[list[str], list[Skill]]:
    skill_blocks: list[str] = []
    activated_skills: list[Skill] = []
    loaded_dynamic_paths_by_name = _get_loaded_skill_paths_by_name(session, dynamic_only=True)
    loaded_all_paths_by_name = _get_loaded_skill_paths_by_name(session, dynamic_only=False)

    for skill in skills:
        skill_content = _read_skill_content(skill)
        if skill_content is None:
            continue

        skill_path = str(skill.skill_path)
        if (
            explicit
            and not should_refresh_user_input_attachments()
            and _is_skill_content_already_in_context(session, skill_path)
        ):
            _mark_skill_loaded(session, skill_path, skill_content, source="explicit")
            loaded_dynamic_paths_by_name[skill.name] = skill_path
            loaded_all_paths_by_name[skill.name] = skill_path
            skill_blocks.append(_fmt_skill_already_in_context(skill.name, skill_path, tools.READ))
            activated_skills.append(skill)
            continue

        if not explicit:
            non_dynamic_path = loaded_all_paths_by_name.get(skill.name)
            dynamic_path = loaded_dynamic_paths_by_name.get(skill.name)
            if non_dynamic_path is not None and non_dynamic_path != dynamic_path:
                continue
            if dynamic_path == skill_path and is_tracked_file_unchanged(session, skill_path):
                continue

        _mark_skill_loaded(session, skill_path, skill_content, source="explicit" if explicit else "dynamic")
        loaded_dynamic_paths_by_name[skill.name] = skill_path
        loaded_all_paths_by_name[skill.name] = skill_path
        skill_blocks.append(_format_skill_block_str(skill, skill_content, explicit=explicit, work_dir=session.work_dir))
        activated_skills.append(skill)

    return skill_blocks, activated_skills


def _collect_dynamic_skills(session: Session, skills: list[Skill]) -> list[Skill]:
    activated_skills: list[Skill] = []
    loaded_dynamic_paths_by_name = _get_loaded_skill_paths_by_name(session, dynamic_only=True)
    loaded_all_paths_by_name = _get_loaded_skill_paths_by_name(session, dynamic_only=False)

    for skill in skills:
        skill_content = _read_skill_content(skill)
        if skill_content is None:
            continue

        skill_path = str(skill.skill_path)
        non_dynamic_path = loaded_all_paths_by_name.get(skill.name)
        dynamic_path = loaded_dynamic_paths_by_name.get(skill.name)
        if non_dynamic_path is not None and non_dynamic_path != dynamic_path:
            continue
        if dynamic_path == skill_path and is_tracked_file_unchanged(session, skill_path):
            continue

        _mark_skill_loaded(session, skill_path, skill_content, source="dynamic")
        loaded_dynamic_paths_by_name[skill.name] = skill_path
        loaded_all_paths_by_name[skill.name] = skill_path
        activated_skills.append(skill)

    return activated_skills


def _build_skill_attachment(
    session: Session, skills: list[Skill], *, explicit: bool
) -> message.DeveloperMessage | None:
    skill_blocks, activated_skills = _collect_skill_blocks(session, skills, explicit=explicit)
    if not skill_blocks:
        return None

    ui_items: list[DeveloperUIItem] = [SkillActivatedUIItem(name=skill.name) for skill in activated_skills]
    return message.DeveloperMessage(
        parts=message.text_parts_from_str(f"<system-reminder>{chr(10).join(skill_blocks)}\n</system-reminder>"),
        ui_extra=DeveloperUIExtra(items=ui_items),
    )


def build_dynamic_skill_listing_attachment(session: Session, skills: list[Skill]) -> message.DeveloperMessage | None:
    activated_skills = _collect_dynamic_skills(session, skills)
    if not activated_skills:
        return None

    content = _format_dynamic_available_skills_str(activated_skills)
    ui_items: list[DeveloperUIItem] = [SkillDiscoveredUIItem(name=skill.name) for skill in activated_skills]
    return message.DeveloperMessage(
        parts=message.text_parts_from_str(f"<system-reminder>{content}\n</system-reminder>"),
        ui_extra=DeveloperUIExtra(items=ui_items),
    )


async def available_skills_attachment_for(
    session: Session,
    *,
    get_available_skills_for_session_fn: Callable[[Session], list[Skill]],
    context_limit: int | None = None,
) -> message.DeveloperMessage | None:
    """Attach the static model-visible skill inventory or announce changes to it."""

    # Exclude disable-model-invocation skills from model-visible inventory and incremental diff announcements.
    all_skills = _sort_skills_for_listing(get_available_skills_for_session_fn(session))
    hidden_names = {skill.name for skill in all_skills if skill.disable_model_invocation}
    skills = [skill for skill in all_skills if not skill.disable_model_invocation]
    effective_context_limit = context_limit
    if effective_context_limit is None and session.last_request_usage is not None:
        effective_context_limit = session.last_request_usage.context_limit

    previous = _get_skill_inventory(session)
    if previous is not None and hidden_names:
        # Upgrading sessions whose older inventory included hidden skills must not announce their names as "Removed".
        previous = {name: meta for name, meta in previous.items() if name not in hidden_names}
    if not skills and previous is None:
        return None

    current = {skill.name: (str(skill.skill_path), skill.description.replace("\n", " ").strip()) for skill in skills}
    marker = session.file_tracker.get(_get_skill_listing_marker_path(session))
    if current != previous or marker is None or marker.skill_listing_descriptions_by_name is None:
        _mark_skill_listing_loaded(session, current)

    removed: list[str] = []
    if previous is None:
        content = format_available_skills_str(skills, context_limit=effective_context_limit)
        names = [skill.name for skill in skills]
    else:
        added: list[str] = []
        updated: list[str] = []
        changed_skills: list[Skill] = []
        for skill in skills:
            before = previous.get(skill.name)
            path, description = current[skill.name]
            if before is None:
                added.append(skill.name)
            elif before[0] != path or (before[1] is not None and before[1] != description):
                updated.append(skill.name)
            else:
                continue
            changed_skills.append(skill)
        removed = sorted(previous.keys() - current.keys())
        names = [skill.name for skill in changed_skills] + removed
        if not names:
            return None

        sections: list[str] = []
        if changed_skills:
            sections.append(
                _fmt_available_skills_added(_build_skills_xml(changed_skills, context_limit=effective_context_limit))
            )
        if added:
            sections.append(f"Added skills: {', '.join(added)}.")
        if updated:
            sections.append(f"Updated skills: {', '.join(updated)}.")
        if removed:
            sections.append(f"Removed skills: {', '.join(removed)}. Remove these entries from the available skills.")
        content = "\n\n".join(sections)

    return message.DeveloperMessage(
        parts=message.text_parts_from_str(f"<system-reminder>{content}\n</system-reminder>"),
        attachment_position="prepend",
        ui_extra=DeveloperUIExtra(
            items=[SkillListingUIItem(names=names, incremental=previous is not None, removed_names=removed)]
        ),
    )


async def available_skills_attachment(session: Session) -> message.DeveloperMessage | None:
    return await available_skills_attachment_for(
        session,
        get_available_skills_for_session_fn=get_available_skills_for_session,
    )


async def skill_attachment_for(
    session: Session,
    *,
    resolve_skill_for_input_fn: Callable[[Session, str], Skill | None],
) -> message.DeveloperMessage | None:
    """Load skill content when user references skills with explicit skill syntax."""

    skill_names = get_skills_from_user_input(session)
    if not skill_names:
        return None

    resolved_skills: list[Skill] = []
    seen_paths: set[str] = set()
    for skill_name in skill_names:
        skill = resolve_skill_for_input_fn(session, skill_name)
        if skill is None:
            continue
        skill_path = str(skill.skill_path)
        if skill_path in seen_paths:
            continue
        seen_paths.add(skill_path)
        resolved_skills.append(skill)

    return _build_skill_attachment(session, resolved_skills, explicit=True)


async def skill_attachment(session: Session) -> message.DeveloperMessage | None:
    return await skill_attachment_for(session, resolve_skill_for_input_fn=resolve_skill_for_input)


async def last_path_skill_attachment(session: Session) -> message.DeveloperMessage | None:
    """Announce nested project-local skills discovered near accessed paths."""

    dynamic_skills = _get_dynamic_skills_for_session(session)
    if not dynamic_skills:
        return None
    return build_dynamic_skill_listing_attachment(session, dynamic_skills)
