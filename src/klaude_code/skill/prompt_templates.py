"""Zero-context-overhead parameterized Markdown prompt templates (.klaude/prompts/*.md)."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from pathlib import Path

_TEMPLATE_INVOCATION_RE = re.compile(r"^/(?P<name>[A-Za-z0-9][A-Za-z0-9_.-]*)(?:\s+(?P<args>.*))?$", re.DOTALL)
_PLACEHOLDER_RE = re.compile(
    r"\$\{(?P<brace_idx>\d+):-(?P<brace_def>[^}]*)\}"
    r"|\$\{@:-(?P<all_def>[^}]*)\}"
    r"|\$\{@:(?P<slice_start>\d+)(?::(?P<slice_len>\d+))?\}"
    r"|\$(?P<pos>\d+)"
    r"|\$ARGUMENTS\b"
    r"|\$@"
)


@dataclass(frozen=True)
class PromptTemplate:
    name: str
    path: Path
    content: str
    location: str  # "user" or "project"


def discover_prompt_templates(*, work_dir: Path) -> dict[str, PromptTemplate]:
    """Load user (~/.klaude/prompts/*.md) and project (<work_dir>/.klaude/prompts/*.md) templates."""
    templates: dict[str, PromptTemplate] = {}
    roots = (
        ("user", Path.home() / ".klaude" / "prompts"),
        ("project", work_dir.resolve() / ".klaude" / "prompts"),
    )
    for location, directory in roots:
        if not directory.is_dir():
            continue
        for md_file in sorted(directory.glob("*.md")):
            if not md_file.is_file() or md_file.name.startswith("."):
                continue
            try:
                content = md_file.read_text(encoding="utf-8").strip()
            except (OSError, UnicodeDecodeError):
                continue
            if not content:
                continue
            templates[md_file.stem] = PromptTemplate(
                name=md_file.stem,
                path=md_file.resolve(),
                content=content,
                location=location,
            )
    return templates


def parse_command_args(raw: str) -> list[str]:
    """Tokenize template arguments using shell-style quoting with safe fallback."""
    stripped = raw.strip()
    if not stripped:
        return []
    try:
        return shlex.split(stripped)
    except ValueError:
        return stripped.split()


def substitute_template_args(template: str, args: list[str]) -> str:
    """Single-pass non-recursive substitution of $1..$N, $@, $ARGUMENTS, ${N:-default}, ${@:N[:L]}."""
    joined_all = " ".join(args)

    def _replace(match: re.Match[str]) -> str:
        if match.group("brace_idx") is not None:
            idx = int(match.group("brace_idx"))
            if 1 <= idx <= len(args) and args[idx - 1]:
                return args[idx - 1]
            return match.group("brace_def") or ""
        if match.group("all_def") is not None:
            return joined_all if joined_all else (match.group("all_def") or "")
        if match.group("slice_start") is not None:
            start = max(1, int(match.group("slice_start"))) - 1
            length_raw = match.group("slice_len")
            sliced = args[start : start + int(length_raw)] if length_raw is not None else args[start:]
            return " ".join(sliced)
        if match.group("pos") is not None:
            idx = int(match.group("pos"))
            return args[idx - 1] if 1 <= idx <= len(args) else ""
        return joined_all

    return _PLACEHOLDER_RE.sub(_replace, template)


def load_prompt_template(name: str, *, work_dir: Path) -> PromptTemplate | None:
    """Load only the requested template file (project overrides user) without scanning unrelated files."""
    if not name or "/" in name or "\\" in name or name.startswith("."):
        return None
    candidates = (
        ("project", work_dir.resolve() / ".klaude" / "prompts" / f"{name}.md"),
        ("user", Path.home() / ".klaude" / "prompts" / f"{name}.md"),
    )
    for location, md_file in candidates:
        if not md_file.is_file():
            continue
        try:
            content = md_file.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError):
            return None
        if content:
            return PromptTemplate(name=name, path=md_file.resolve(), content=content, location=location)
    return None


def expand_prompt_template(text: str, *, work_dir: Path) -> str:
    """Expand ``/<template_name> [args...]`` when a matching Markdown template exists."""
    stripped = text.strip()
    if not stripped.startswith("/") or stripped.startswith(("/skill:", "//skill:")):
        return text
    match = _TEMPLATE_INVOCATION_RE.match(stripped)
    if match is None:
        return text
    name = match.group("name")
    template = load_prompt_template(name, work_dir=work_dir)
    if template is None:
        return text
    args = parse_command_args(match.group("args") or "")
    return substitute_template_args(template.content, args)
