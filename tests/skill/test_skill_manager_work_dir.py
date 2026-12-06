"""Regression tests: skill manager access is keyed by work_dir, not process CWD.

Restored sessions and child agents may use directories other than the process CWD.
"""

from pathlib import Path

import pytest

from klaude_code.skill import loader as skill_loader
from klaude_code.skill.loader import SkillLoader


def _write_project_skill(project_dir: Path, name: str) -> None:
    skill_file = project_dir / ".claude" / "skills" / name / "SKILL.md"
    skill_file.parent.mkdir(parents=True)
    skill_file.write_text(f"---\nname: {name}\ndescription: project skill\n---\n", encoding="utf-8")


@pytest.fixture
def isolated_manager(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    del tmp_path
    monkeypatch.setattr(SkillLoader, "USER_SKILLS_DIRS", [])


def test_available_skills_are_per_work_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, isolated_manager: None
) -> None:
    del isolated_manager
    project_a = tmp_path / "project-a"
    project_b = tmp_path / "project-b"
    project_a.mkdir()
    project_b.mkdir()
    _write_project_skill(project_a, "skill-a")
    _write_project_skill(project_b, "skill-b")

    # The process CWD points at neither project.
    process_cwd = tmp_path / "process-cwd"
    process_cwd.mkdir()
    monkeypatch.chdir(process_cwd)

    names_a = {name for name, _desc, _loc in skill_loader.get_available_skills(project_a)}
    names_b = {name for name, _desc, _loc in skill_loader.get_available_skills(project_b)}

    assert names_a == {"skill-a"}
    assert names_b == {"skill-b"}


def test_loader_cache_is_keyed_by_resolved_work_dir(tmp_path: Path, isolated_manager: None) -> None:
    del isolated_manager
    project = tmp_path / "project"
    project.mkdir()
    _write_project_skill(project, "cached-skill")

    first = skill_loader.get_skill_loader(project)
    second = skill_loader.get_skill_loader(project / "." / "..")
    assert first.list_skills() == ["cached-skill"]
    assert second.list_skills() == []  # parent dir is a different workspace

    assert first.get_skill("cached-skill") is not None
    assert skill_loader.list_skill_names(project) == ["cached-skill"]


def test_skill_discovery_refreshes_existing_and_fresh_loaders(tmp_path: Path, isolated_manager: None) -> None:
    del isolated_manager
    assert not skill_loader.get_available_skills(tmp_path)
    _write_project_skill(tmp_path, "one")
    skill_file = tmp_path / ".claude/skills/one/SKILL.md"

    def inventory() -> list[tuple[str, str, str]]:
        managed = skill_loader.get_available_skills(tmp_path)
        fresh = SkillLoader().discover_skills(tmp_path)
        assert managed == [(skill.name, skill.description, skill.location) for skill in fresh]
        return managed

    assert inventory() == [("one", "project skill", "project")]
    skill_file.write_text("---\nname: one\ndescription: changed in place\n---\n", encoding="utf-8")
    assert inventory() == [("one", "changed in place", "project")]
    renamed = skill_file.parent.with_name("two")
    skill_file.parent.rename(renamed)
    assert inventory() == [("one", "changed in place", "project")]
    skill = skill_loader.get_skill_loader(tmp_path).get_skill("one")
    assert skill is not None and skill.base_dir == renamed.resolve()
    (renamed / "SKILL.md").rename(renamed / "NOT-A-SKILL.md")
    assert not inventory()


def test_skill_loader_invalidates_atomic_replace_with_same_size_and_mtime(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from klaude_code.skill.loader import SkillLoader

    monkeypatch.setattr(SkillLoader, "USER_SKILLS_DIRS", [])
    skill_dir = tmp_path / ".claude" / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    skill_file = skill_dir / "SKILL.md"
    old_text = "---\nname: demo\ndescription: AAAA\n---\n"
    new_text = "---\nname: demo\ndescription: BBBB\n---\n"
    assert len(old_text) == len(new_text)
    skill_file.write_text(old_text, encoding="utf-8")
    old_stat = skill_file.stat()

    loader = SkillLoader()
    first = loader.discover_skills(tmp_path)
    assert [s.description for s in first] == ["AAAA"]

    tmp_file = skill_dir / "SKILL.md.tmp"
    tmp_file.write_text(new_text, encoding="utf-8")
    os.utime(tmp_file, ns=(old_stat.st_atime_ns, old_stat.st_mtime_ns))
    os.replace(tmp_file, skill_file)

    second = loader.discover_skills(tmp_path)
    assert [s.description for s in second] == ["BBBB"]
