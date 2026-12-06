"""Locked, atomic JSON store for ~/.klaude/klaude-auth.json."""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from filelock import FileLock

# Maximum time to wait for lock acquisition. A holder can legitimately spend a
# slow token request inside the lock (ChatGPT allows 40s of connect wait plus a
# 30s read), so a waiter must outlast that instead of failing while another
# process is still refreshing.
LOCK_TIMEOUT_SECONDS = 120

_REMOVED_GITHUB_COPILOT_STORAGE_KEYS = ("github-copilot", "copilot")


def lock_file_for(path: Path) -> Path:
    return path.with_suffix(".lock")


def load_store(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data: Any = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return {}
    return cast(dict[str, Any], data) if isinstance(data, dict) else {}


def save_store(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp_path, path)


def delete_store(path: Path) -> None:
    if path.exists():
        path.unlink()


def update_store[T](
    path: Path,
    mutate: Callable[[dict[str, Any]], T],
    *,
    timeout: float = LOCK_TIMEOUT_SECONDS,
    locked: bool = False,
    delete_if_empty: bool = False,
) -> T:
    """Atomically read, mutate, and persist the auth store under a cross-process FileLock."""

    def _run() -> T:
        store = load_store(path)
        result = mutate(store)
        if delete_if_empty and not store:
            delete_store(path)
        else:
            save_store(path, store)
        return result

    if locked:
        return _run()
    path.parent.mkdir(parents=True, exist_ok=True)
    with FileLock(lock_file_for(path), timeout=timeout):
        return _run()


def has_removed_github_copilot_auth_state() -> bool:
    from klaude_code.auth import base

    store = load_store(base.KLAUDE_AUTH_FILE)
    return any(key in store for key in _REMOVED_GITHUB_COPILOT_STORAGE_KEYS)


def delete_removed_github_copilot_auth_state() -> bool:
    from klaude_code.auth import base

    def _mutate(store: dict[str, Any]) -> bool:
        changed = False
        for key in _REMOVED_GITHUB_COPILOT_STORAGE_KEYS:
            changed = store.pop(key, None) is not None or changed
        return changed

    path = base.KLAUDE_AUTH_FILE
    if not path.exists():
        return False
    with FileLock(lock_file_for(path), timeout=LOCK_TIMEOUT_SECONDS):
        store = load_store(path)
        changed = _mutate(store)
        if not changed:
            return False
        if store:
            save_store(path, store)
        else:
            delete_store(path)
        return True
