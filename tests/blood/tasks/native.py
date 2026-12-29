"""Build the isolated native task probes and run them under the test home."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

import pytest

from klaude_code.session import Session

ROOT = Path(__file__).resolve().parents[3]
OWNER = "parent"


def build_probe(tmp_path_factory: pytest.TempPathFactory, program: Literal["probe", "live", "cli"] = "probe") -> Path:
    binary_override = os.getenv("KLAUDE_PROCESS_BINARY")
    if program == "cli" and binary_override:
        return Path(binary_override).resolve(strict=True)
    compiler = os.getenv("BLOOD") or str(ROOT / "build/toolchain/blood")
    if not Path(compiler).is_file():
        compiler = shutil.which("blood") or ""
    if not compiler:
        pytest.skip("Blood toolchain missing")
    binary = tmp_path_factory.mktemp("task-probe") / "task-probe"
    if program == "cli":
        command = [ROOT / "scripts/blood-build", "--offline", "--dev", "-o", binary]
    else:
        modules = ["files", "shell", "tasks"] if program == "probe" else []
        driver = Path(__file__).with_name(f"{program}.blood")
        command = [ROOT / "scripts/blood-module", "--driver", driver, binary, *modules]
    subprocess.run(command, check=True, timeout=180, env={**os.environ, "BLOOD": compiler})
    return binary


def invoke(probe: Path, work: Path, **options: Any) -> Any:
    directory = Session.paths(work).session_dir(OWNER)
    body = {"owner": OWNER, "dir": str(directory), "meta": {"id": OWNER}, "work_dir": str(work), **options}
    result = subprocess.run(
        [probe],
        cwd=work,
        input=json.dumps(body, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
        env={
            "HOME": str(Path.home()),
            "PATH": os.environ["PATH"],
            "TMPDIR": str(Path.home()),
            "KLAUDE_ASSETS": str(ROOT / "src/klaude_code"),
        },
    )
    return json.loads(result.stdout)


def git(work: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", work, "-c", "user.name=Klaude", "-c", "user.email=unit@example.org", *args],
        env={"HOME": str(Path.home()), "PATH": os.environ["PATH"]},
        capture_output=True,
        check=True,
        timeout=15,
        text=True,
    ).stdout.strip()
