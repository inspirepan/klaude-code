import html
import os
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import ClassVar
from xml.sax.saxutils import escape

import yaml

from klaude_code.config.builtin_config import SAFE_YAML_LOADER
from klaude_code.const import find_git_repo_root
from klaude_code.log import log_debug

SKILL_XML_ENTRY_PATTERN = re.compile(
    r"""<skill\s[^>]*?name="(?P<name>[^"]*)"[^>]*?path="(?P<location>[^"]*)\"""",
    re.DOTALL,
)

# Sessions persisted before the listing became one line per skill still hold the nested
# element form. Resuming one of those must not lose skill-listing state, or the whole
# listing gets re-injected.
_LEGACY_SKILL_XML_ENTRY_PATTERN = re.compile(
    r"<skill>.*?<name>(?P<name>.*?)</name>.*?<location>(?P<location>.*?)</location>.*?</skill>",
    re.DOTALL,
)


def extract_skill_listing_paths_from_xml(skills_xml: str) -> dict[str, str]:
    """Extract skill-name to skill-path mappings from serialized skill listing XML."""
    matches = list(SKILL_XML_ENTRY_PATTERN.finditer(skills_xml)) or list(
        _LEGACY_SKILL_XML_ENTRY_PATTERN.finditer(skills_xml)
    )
    return {html.unescape(match.group("name")): html.unescape(match.group("location")) for match in matches}


def _resolve_skill_discovery_scope(path: Path, work_dir: Path) -> tuple[Path, Path, bool]:
    resolved_work_dir = work_dir.resolve()
    full_path = (resolved_work_dir / path).resolve() if not path.is_absolute() else path.resolve()
    anchor_dir = full_path if full_path.is_dir() else full_path.parent

    try:
        anchor_dir.relative_to(resolved_work_dir)
    except ValueError:
        repo_root = find_git_repo_root(work_dir=anchor_dir)
        if repo_root is not None:
            return anchor_dir, repo_root, True
        return anchor_dir, anchor_dir, True

    return anchor_dir, resolved_work_dir, False


@lru_cache(maxsize=512)
def get_candidate_skill_dirs_for_anchor(
    anchor_dir: Path, boundary_dir: Path, include_boundary: bool
) -> tuple[tuple[str, int], ...]:
    candidate_dirs: dict[str, int] = {}
    current_dir = anchor_dir

    while True:
        if include_boundary or current_dir != boundary_dir:
            try:
                depth = len(current_dir.relative_to(boundary_dir).parts)
            except ValueError:
                break

            for project_dir in SkillLoader.PROJECT_SKILLS_DIRS:
                skill_dir = (
                    (current_dir / project_dir).resolve() if not project_dir.is_absolute() else project_dir.resolve()
                )
                if not skill_dir.exists() or not skill_dir.is_dir():
                    continue
                skill_dir_str = str(skill_dir)
                existing_depth = candidate_dirs.get(skill_dir_str)
                if existing_depth is None or depth > existing_depth:
                    candidate_dirs[skill_dir_str] = depth

        if current_dir == boundary_dir or current_dir.parent == current_dir:
            break
        current_dir = current_dir.parent

    return tuple(sorted(candidate_dirs.items()))


@dataclass
class Skill:
    name: str  # Skill identifier (lowercase-hyphen)
    description: str  # What the skill does and when to use it
    location: str  # Skill source: 'user' or 'project'
    skill_path: Path
    base_dir: Path
    license: str | None = None
    allowed_tools: list[str] | None = None
    metadata: dict[str, str] | None = None
    disable_model_invocation: bool = False

    @property
    def short_description(self) -> str:
        """Get short description for display in completions.

        Returns metadata['short-description'] if available, otherwise falls back to description.
        """
        if self.metadata and "short-description" in self.metadata:
            return self.metadata["short-description"]
        return self.description


def _stat(path: str) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError:
        return None


type _DirStamp = tuple[int, int, int, int]
type _FileStamp = tuple[int, int, int, int, int]


def _directory_stamp(stat: os.stat_result | None) -> _DirStamp | None:
    return (stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns) if stat is not None else None


def _file_stamp(stat: os.stat_result | None) -> _FileStamp | None:
    return (stat.st_dev, stat.st_ino, stat.st_ctime_ns, stat.st_mtime_ns, stat.st_size) if stat is not None else None


_UNQUOTED_COLON_LINE_RE = re.compile(r"^([A-Za-z0-9_-]+:\s+)(.+)$")


def _repair_yaml_unquoted_colons(raw_yaml: str) -> str:
    """Quote plain scalar frontmatter values containing ': ' while preserving comments and valid booleans."""
    repaired: list[str] = []
    for line in raw_yaml.splitlines():
        match = _UNQUOTED_COLON_LINE_RE.match(line)
        if match:
            prefix, raw_value = match.group(1), match.group(2).strip()
            # Preserve inline YAML comments (e.g. `disable-model-invocation: true # scope: manual`).
            value_part, comment_sep, comment_part = raw_value.partition(" #")
            value = value_part.strip()
            if (
                ": " in value
                and not value.startswith(('"', "'", "[", "{", "|", ">"))
                and value.lower() not in {"true", "false", "null", "yes", "no"}
            ):
                escaped = value.replace("\\", "\\\\").replace('"', '\\"')
                suffix = f"{comment_sep}{comment_part}" if comment_sep else ""
                repaired.append(f'{prefix}"{escaped}"{suffix}')
                continue
        repaired.append(line)
    return "\n".join(repaired)


@lru_cache(maxsize=4096)
def _read_frontmatter(path: Path, dev: int, ino: int, ctime_ns: int, mtime_ns: int, size: int) -> dict[str, object]:
    del dev, ino, ctime_ns, mtime_ns, size
    content = path.read_text(encoding="utf-8")
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) >= 3:
            raw_yaml = parts[1]
            try:
                loaded: object = yaml.load(raw_yaml, Loader=SAFE_YAML_LOADER)
            except yaml.YAMLError:
                loaded = yaml.load(_repair_yaml_unquoted_colons(raw_yaml), Loader=SAFE_YAML_LOADER)
            if isinstance(loaded, dict):
                return dict(loaded)  # type: ignore[arg-type]
    return {}


@dataclass
class _DiscoverySnapshot:
    directories: dict[str, _DirStamp | None]
    files: dict[str, _FileStamp | None]
    skills: list[Skill]
    selected: dict[str, Skill]
    warnings: dict[str, list[str]]

    def is_current(self) -> bool:
        return all(_directory_stamp(_stat(path)) == stamp for path, stamp in self.directories.items()) and all(
            _file_stamp(_stat(path)) == stamp for path, stamp in self.files.items()
        )


class _DiscoveryCache:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.snapshot: _DiscoverySnapshot | None = None


@lru_cache(maxsize=32)
def _discovery_cache(work_dir: Path, user_dirs: tuple[Path, ...], project_dirs: tuple[Path, ...]) -> _DiscoveryCache:
    return _DiscoveryCache()


class SkillLoader:
    """Load and manage Claude Skills from SKILL.md files"""

    # User-level skills directories (checked in order, later ones override earlier ones with same name)
    USER_SKILLS_DIRS: ClassVar[list[Path]] = [
        Path("~/.claude/skills"),
        Path("~/.klaude/skills"),
        Path("~/.agents/skills"),
        Path("~/.config/agents/skills"),
    ]
    # Project-level skills directories (checked in order, later ones override earlier ones with same name)
    PROJECT_SKILLS_DIRS: ClassVar[list[Path]] = [
        Path("./.claude/skills"),
        Path("./.agents/skills"),
    ]

    def __init__(self) -> None:
        self.loaded_skills: dict[str, Skill] = {}
        self.skill_warnings_by_location: dict[str, list[str]] = {"user": [], "project": []}

    def iter_skill_files(self, root_dir: Path) -> list[Path]:
        return self._scan_skill_files(root_dir, {})

    def _scan_skill_files(self, root_dir: Path, directories: dict[str, _DirStamp | None]) -> list[Path]:
        skill_files: list[Path] = []
        visited_dirs: set[tuple[int, int]] = set()

        for dirpath, dirnames, filenames in os.walk(str(root_dir), topdown=True, followlinks=True):
            stamp = _directory_stamp(_stat(dirpath))
            directories[dirpath] = stamp
            if stamp is None or stamp[:2] in visited_dirs:
                dirnames[:] = []
                continue
            visited_dirs.add(stamp[:2])
            dirnames[:] = [name for name in dirnames if not name.startswith(".")]

            if "SKILL.md" in filenames:
                skill_files.append(Path(dirpath) / "SKILL.md")

        return skill_files

    def _get_project_skill_candidates(self, work_dir: Path) -> tuple[Path, ...]:
        return tuple(
            ancestor / project_dir
            for ancestor in (work_dir, *work_dir.parents)
            for project_dir in reversed(self.PROJECT_SKILLS_DIRS)
        )

    @staticmethod
    def _get_project_skill_dirs(user_dirs: tuple[Path, ...], candidates: tuple[Path, ...]) -> list[Path]:
        seen = {directory.resolve() for directory in user_dirs}
        dirs: list[Path] = []
        # Deduplicate highest priority first, then load distant ancestors first.
        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            dirs.append(resolved)
        return dirs[::-1]

    def load_skill(self, skill_path: Path, location: str) -> Skill | None:
        """Load single skill from SKILL.md file

        Args:
            skill_path: Path to SKILL.md file
            location: Skill location ('user' or 'project')

        Returns:
            Skill object or None if loading failed
        """
        stamp = _file_stamp(_stat(str(skill_path)))
        if stamp is None:
            return None
        return self._load_skill(skill_path, location, stamp)

    def _load_skill(self, skill_path: Path, location: str, stamp: _FileStamp) -> Skill | None:
        try:
            resolved = skill_path.resolve()
            frontmatter = _read_frontmatter(resolved, *stamp)

            name_val = frontmatter.get("name")
            description = str(frontmatter.get("description", ""))
            parent_dir_name = skill_path.parent.name
            name = str(name_val).strip() if name_val is not None else ""
            if not name:
                name = parent_dir_name

            if not description:
                return None

            if name != parent_dir_name:
                warning = (
                    f'skill name "{name}" should match directory name "{parent_dir_name}":\n- [{location}] {skill_path}'
                )
                self.skill_warnings_by_location.setdefault(location, []).append(warning)

            license_val = frontmatter.get("license")
            allowed_tools_val = frontmatter.get("allowed-tools")
            metadata_val = frontmatter.get("metadata")

            allowed_tools: list[str] | None = None
            if isinstance(allowed_tools_val, list):
                allowed_tools = [str(t) for t in allowed_tools_val]  # type: ignore[misc]

            metadata: dict[str, str] | None = None
            if isinstance(metadata_val, dict):
                metadata = {str(k): str(v) for k, v in metadata_val.items()}  # type: ignore[misc]

            disable_raw = frontmatter.get("disable-model-invocation")
            disable_model_invocation = disable_raw is True or (
                isinstance(disable_raw, str) and disable_raw.strip().lower() in {"true", "yes", "1"}
            )

            skill = Skill(
                name=name,
                description=description,
                location=location,
                license=str(license_val) if license_val is not None else None,
                allowed_tools=allowed_tools,
                metadata=metadata,
                skill_path=resolved,
                base_dir=skill_path.parent.resolve(),
                disable_model_invocation=disable_model_invocation,
            )

            return skill

        except (OSError, yaml.YAMLError) as e:
            log_debug(f"Failed to load skill from {skill_path}: {e}")
            return None

    def discover_skills(self, work_dir: Path) -> list[Skill]:
        """Recursively find all SKILL.md files and load them from user and project directories.

        Loading order (lower priority first, higher priority overrides):
        1. User skills (~/.claude/skills/, ~/.klaude/skills/, ~/.agents/skills/, ~/.config/agents/skills/) - user-level
        2. Project skills (.claude/skills/, .agents/skills/ at every ancestor from filesystem root
           to work_dir) - project-level, nearest directory wins

        Args:
            work_dir: Project root directory for project skill discovery.

        Returns:
            List of successfully loaded Skill objects
        """
        work_dir = work_dir.resolve()
        user_dirs = tuple(directory.expanduser() for directory in self.USER_SKILLS_DIRS)
        cache = _discovery_cache(work_dir, user_dirs, tuple(self.PROJECT_SKILLS_DIRS))
        with cache.lock:
            snapshot = cache.snapshot
            if snapshot is None or not snapshot.is_current():
                snapshot = self._discover_skills(work_dir, user_dirs)
                cache.snapshot = snapshot
            self.loaded_skills = snapshot.selected.copy()
            self.skill_warnings_by_location = {key: values.copy() for key, values in snapshot.warnings.items()}
            return snapshot.skills.copy()

    def _discover_skills(self, work_dir: Path, user_dirs: tuple[Path, ...]) -> _DiscoverySnapshot:
        skills: list[Skill] = []
        priority = {"user": 0, "project": 1}
        selected: dict[str, Skill] = {}
        self.skill_warnings_by_location = {"user": [], "project": []}
        candidates = self._get_project_skill_candidates(work_dir)
        directories = {str(path): _directory_stamp(_stat(str(path))) for path in (*user_dirs, *candidates)}
        files: dict[str, _FileStamp | None] = {}

        def register(skill: Skill) -> None:
            existing = selected.get(skill.name)
            if existing is None:
                selected[skill.name] = skill
                return

            # Same resolved path found through different directory entries (e.g. symlinks) — skip silently.
            if skill.skill_path == existing.skill_path:
                return

            if priority.get(skill.location, -1) >= priority.get(existing.location, -1):
                warning = (
                    f'duplicate "{skill.name}" skill:\n'
                    f"- [{existing.location}] {existing.skill_path}\n"
                    f"- [{skill.location}] {skill.skill_path} (using this)"
                )
                self.skill_warnings_by_location.setdefault(skill.location, []).append(warning)
                selected[skill.name] = skill
                return

            warning = (
                f'duplicate "{skill.name}" skill:\n'
                f"- [{skill.location}] {skill.skill_path}\n"
                f"- [{existing.location}] {existing.skill_path} (using this)"
            )
            self.skill_warnings_by_location.setdefault(skill.location, []).append(warning)

        for location, roots in (("user", user_dirs), ("project", self._get_project_skill_dirs(user_dirs, candidates))):
            for root in roots:
                for skill_file in self._scan_skill_files(root, directories):
                    path = str(skill_file)
                    stamp = files[path] = _file_stamp(_stat(path))
                    skill = self._load_skill(skill_file, location, stamp) if stamp is not None else None
                    if skill:
                        skills.append(skill)
                        register(skill)

        if selected:
            user_count = sum(1 for s in selected.values() if s.location == "user")
            project_count = sum(1 for s in selected.values() if s.location == "project")
            parts: list[str] = []
            if user_count > 0:
                parts.append(f"{user_count} user")
            if project_count > 0:
                parts.append(f"{project_count} project")
            log_debug(f"Loaded {len(selected)} Claude Skills ({', '.join(parts)})")

        return _DiscoverySnapshot(directories, files, skills, selected, self.skill_warnings_by_location)

    def get_skill(self, name: str) -> Skill | None:
        """Get loaded skill by name

        Args:
            name: Skill name (supports both 'skill-name' and 'namespace:skill-name')

        Returns:
            Skill object or None if not found
        """
        # Prefer exact match first (supports namespaced skill names).
        skill = self.loaded_skills.get(name)
        if skill is not None:
            return skill

        # Support both formats: 'pdf' and 'document-skills:pdf'
        if ":" in name:
            short = name.split(":")[-1]
            return self.loaded_skills.get(short)

        return None

    def list_skills(self) -> list[str]:
        """Get list of all loaded skill names"""
        return list(self.loaded_skills.keys())

    def get_skills_xml(self, *, context_limit: int | None = None) -> str:
        """Generate skill metadata in XML-like format for system prompt.

        Excludes skills marked ``disable-model-invocation: true`` and applies a
        2% context-window budget (capped at 40k chars / ~10k tokens) with
        graceful description degradation so large skill catalogs cannot bloat
        the prompt.
        """
        max_desc_chars = 1024
        if context_limit is not None and context_limit > 0:
            char_budget = min(40_000, max(512, int(context_limit * 0.02 * 4)))
        else:
            char_budget = 32_000

        location_order = {"project": 0, "user": 1}
        visible_skills = [
            skill
            for skill in sorted(self.loaded_skills.values(), key=lambda s: location_order.get(s.location, 3))
            if not skill.disable_model_invocation
        ]

        def _render_entries(*, include_description: bool) -> list[str]:
            entries: list[str] = []
            for skill in visible_skills:
                name = escape(skill.name)
                desc_raw = skill.description.replace("\n", " ").strip()
                if len(desc_raw) > max_desc_chars:
                    desc_raw = desc_raw[: max_desc_chars - 1].rstrip() + "…"
                description = escape(desc_raw) if include_description else ""
                path = escape(str(skill.skill_path))
                base_dir_attr = (
                    f' base_dir="{escape(str(skill.base_dir))}"' if skill.base_dir != skill.skill_path.parent else ""
                )
                entries.append(f'  <skill name="{name}" path="{path}"{base_dir_attr}>{description}</skill>')
            return entries

        xml_parts = _render_entries(include_description=True)
        if sum(len(part) + 1 for part in xml_parts) > char_budget:
            xml_parts = _render_entries(include_description=False)
        if sum(len(part) + 1 for part in xml_parts) > char_budget:
            omission_reserve = 72
            effective_budget = max(128, char_budget - omission_reserve)
            kept: list[str] = []
            used = 0
            for part in xml_parts:
                if kept and used + len(part) + 1 > effective_budget:
                    break
                kept.append(part)
                used += len(part) + 1
            omitted = len(xml_parts) - len(kept)
            if omitted > 0:
                kept.append(f"  <!-- {omitted} additional skills omitted due to context budget -->")
            xml_parts = kept
        return "\n".join(xml_parts)


def discover_skills_near_paths(paths: Iterable[str], *, work_dir: Path) -> list[Skill]:
    """Discover project-local skills from nested skill dirs near accessed paths.

    For paths inside ``work_dir``, walk upward toward ``work_dir`` and check each
    ancestor for ``.claude/skills`` and ``.agents/skills``. ``work_dir`` itself is
    excluded because those top-level project skills are already part of the normal
    static skill discovery process.

    For paths outside ``work_dir``, treat the nearest git repo root as the discovery
    boundary and include that root so external project-level skills can be discovered.

    When multiple nested directories define the same skill name, the definition from
    the deeper directory wins.
    """

    candidate_dirs: dict[Path, int] = {}
    seen_scopes: set[tuple[Path, Path, bool]] = set()

    for raw_path in paths:
        anchor_dir, boundary_dir, include_boundary = _resolve_skill_discovery_scope(Path(raw_path), work_dir)
        scope = (anchor_dir, boundary_dir, include_boundary)
        if scope in seen_scopes:
            continue
        seen_scopes.add(scope)

        for skill_dir_str, depth in get_candidate_skill_dirs_for_anchor(anchor_dir, boundary_dir, include_boundary):
            skill_dir = Path(skill_dir_str)
            existing_depth = candidate_dirs.get(skill_dir)
            if existing_depth is None or depth > existing_depth:
                candidate_dirs[skill_dir] = depth

    loader = SkillLoader()
    selected_by_name: dict[str, tuple[Skill, int]] = {}

    for skill_dir, depth in sorted(candidate_dirs.items(), key=lambda item: item[1]):
        for skill_file in loader.iter_skill_files(skill_dir):
            skill = loader.load_skill(skill_file, location="project")
            if skill is None:
                continue

            existing = selected_by_name.get(skill.name)
            if existing is None:
                selected_by_name[skill.name] = (skill, depth)
                continue

            if skill.skill_path == existing[0].skill_path:
                continue

            if depth >= existing[1]:
                selected_by_name[skill.name] = (skill, depth)

    return [skill for skill, _depth in sorted(selected_by_name.values(), key=lambda item: item[1], reverse=True)]


def get_skill_loader(work_dir: Path) -> SkillLoader:
    """Discover skills for a project directory, backed by the stat-validated discovery cache."""
    loader = SkillLoader()
    loader.discover_skills(work_dir=work_dir.resolve())
    return loader


def get_available_skills(work_dir: Path) -> list[tuple[str, str, str]]:
    """Return available skills as (name, short_description, location) ordered by project > user."""
    loader = get_skill_loader(work_dir)
    skills = [(s.name, s.short_description, s.location) for s in loader.loaded_skills.values()]
    location_order = {"project": 0, "user": 1}
    skills.sort(key=lambda x: location_order.get(x[2], 3))
    return skills


def list_skill_names(work_dir: Path) -> list[str]:
    """Return all loaded skill names for a project directory."""
    return get_skill_loader(work_dir).list_skills()


def get_skill_names_by_location(work_dir: Path) -> dict[str, list[str]]:
    """Return sorted skill names grouped by location ('user' / 'project'), or {} when empty or unavailable."""
    try:
        result: dict[str, list[str]] = {"user": [], "project": []}
        for name, _desc, location in get_available_skills(work_dir):
            if location in result:
                result[location].append(name)
        if not result["user"] and not result["project"]:
            return {}
        result["user"].sort()
        result["project"].sort()
        return result
    except Exception:
        return {}


def get_skill_warnings_by_location(work_dir: Path) -> dict[str, list[str]]:
    """Return sorted skill discovery warnings grouped by location ('user' / 'project')."""
    try:
        warnings = get_skill_loader(work_dir).skill_warnings_by_location
        result = {
            "user": sorted(warnings.get("user", [])),
            "project": sorted(warnings.get("project", [])),
        }
        if not result["user"] and not result["project"]:
            return {}
        return result
    except Exception:
        return {}
