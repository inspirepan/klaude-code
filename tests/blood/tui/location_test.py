"""Compare terminal location patches with the original prompt on real local Git repositories."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from klaude_code.tui.input.prompt_toolkit import _get_git_info

ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(scope="module")
def probe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    compiler = os.getenv("BLOOD") or str(ROOT / "build/toolchain/blood")
    if not Path(compiler).is_file():
        compiler = shutil.which("blood") or ""
    if not compiler:
        pytest.skip("Blood toolchain missing")
    stage = tmp_path_factory.mktemp("location-probe")
    pkg = stage / "src"
    pkg.mkdir()
    for path in (
        ROOT / "blood/common/json.blood",
        ROOT / "blood/cli/location.blood",
        *Path(__file__).parent.glob("location_*.blood"),
    ):
        shutil.copy(path, pkg)
    (pkg / "package.blood").write_text('Package { name: "klaude", entry: "klaude.main", toolchain: "0.0.26" }\n')
    env = {"PATH": os.environ["PATH"], "HOME": str(stage), "BLOOD_TOOLCHAIN": "local"}
    binary = stage / "location"
    for args in (["test", "--offline"], ["build", "--dev", "--offline", "-o", str(binary)]):
        subprocess.run([Path(compiler).resolve(), *args], env=env, cwd=pkg, check=True, timeout=60)
    return binary


def test_terminal_location(probe: Path, tmp_path: Path) -> None:
    repo = tmp_path / "app"
    repo.mkdir()
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}

    def git(*args: str) -> None:
        command = ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.org", *args]
        subprocess.run(command, cwd=repo, env=env, capture_output=True, check=True, timeout=10)

    def read(*dirs: Path) -> list[dict[str, str]]:
        # The prompt must work with no Git executable, even with unrelated process-level Git settings.
        isolated = {**env, "PATH": "", "GIT_DIR": str(repo / ".git"), "GIT_WORK_TREE": str(repo)}
        output = subprocess.check_output([probe, *dirs], cwd=tmp_path, text=True, env=isolated, timeout=5)
        return [json.loads(line) for line in output.splitlines()]

    def compare(*dirs: Path) -> None:
        expected = []
        for directory in dirs:
            display, branch = _get_git_info(directory)
            expected.append({"repo_display": display or "", "branch": branch or ""})
        assert read(*dirs) == expected

    git("init", "-b", "main")
    compare(repo)
    git("remote", "add", "upstream", "https://example.org/wrong/name")
    git("remote", "add", "origin", "git@forge:team/app.git")
    git("commit", "--allow-empty", "-m", "initial")
    nested = repo / "src" / "nested"
    nested.mkdir(parents=True)
    tree = tmp_path / "worktree"
    git("worktree", "add", "-b", "topic/新", str(tree))
    compare(repo, nested, tree, tmp_path)
    pointer = tree / ".git"
    target = pointer.read_text().strip().removeprefix("gitdir: ")
    pointer.write_text(f"gitdir: {os.path.relpath(target, tree)}\n")
    compare(tree)
    (nested / ".git").write_text("bad pointer\n")
    git("switch", "--detach")
    compare(repo, nested, tmp_path)

    for remote, display in [
        ("https://fixture-user:password@example.org/team/app.git?token=private#fragment", "team/app"),
        ("ssh://fixture-user@example.org:2022/group/组织/app.git", "组织/app"),
        ("https://fixture-user:password@example.org/app.git", ""),
    ]:
        git("remote", "set-url", "origin", remote)
        assert read(repo) == [{"repo_display": display, "branch": ""}]

    git("switch", "main")
    (repo / ".git" / "config").write_bytes(b"# invalid UTF-8: \xff\n")
    compare(repo)
