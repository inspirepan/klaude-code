"""Project-local storage for unsent input drafts."""

import os
import re
import tempfile
import time
from contextlib import suppress
from hashlib import sha256
from pathlib import Path

from klaude_code.const import ProjectPaths, project_key_from_path
from klaude_code.tui.workspace import active_work_dir

_MAX_DRAFT_BYTES = 256 * 1024
_DRAFT_TTL_SECONDS = 7 * 24 * 60 * 60
_SAFE_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


class SessionDraftStore:
    """Store at most 256 KiB of UTF-8 per session in the active project's draft directory."""

    def __init__(self, base_dir: Path | None = None, *, project: ProjectPaths | None = None) -> None:
        if base_dir is None:
            with suppress(OSError, RuntimeError, ValueError):
                if project is None:
                    project = ProjectPaths(project_key_from_path(active_work_dir()))
                base_dir = project.base_dir / "input" / "drafts"
        self._base_dir = base_dir

    def _path(self, session_id: str) -> Path | None:
        if self._base_dir is None:
            return None
        if not _SAFE_SESSION_ID.fullmatch(session_id):
            # The dot keeps hashed IDs distinct from literal safe IDs.
            session_id = "id." + sha256(session_id.encode("utf-8", errors="surrogatepass")).hexdigest()
        return self._base_dir / f"{session_id}.txt"

    def load(self, session_id: str) -> str | None:
        path = self._path(session_id)
        if path is None:
            return None
        try:
            with path.open("rb") as draft:
                data = draft.read(_MAX_DRAFT_BYTES + 1)
            if len(data) <= _MAX_DRAFT_BYTES:
                text = data.decode("utf-8")
                return text if text and not text.isspace() else None
        except (OSError, ValueError):
            pass
        return None

    def has_draft(self, session_id: str) -> bool:
        path = self._path(session_id)
        if path is None:
            return False
        try:
            return path.stat().st_size > 0
        except FileNotFoundError:
            return False

    def save(self, session_id: str, text: str) -> None:
        if not text or text.isspace():
            self.clear(session_id)
            return
        path = self._path(session_id)
        if path is None or len(text) > _MAX_DRAFT_BYTES:
            return

        temporary_path = None
        try:
            data = text.encode("utf-8")
            if len(data) > _MAX_DRAFT_BYTES:
                return
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            # NamedTemporaryFile creates the file exclusively with mode 0o600.
            with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp", delete=False) as draft:
                temporary_path = Path(draft.name)
                draft.write(data)
            os.replace(temporary_path, path)
            temporary_path = None
            self._prune(path.parent)
        except (OSError, ValueError):
            pass
        finally:
            if temporary_path is not None:
                with suppress(OSError):
                    temporary_path.unlink(missing_ok=True)

    def clear(self, session_id: str) -> None:
        path = self._path(session_id)
        if path is not None:
            with suppress(OSError, ValueError):
                path.unlink(missing_ok=True)

    @staticmethod
    def _prune(directory: Path) -> None:
        cutoff = time.time() - _DRAFT_TTL_SECONDS
        for path in directory.glob("*.txt"):
            with suppress(OSError):
                if path.stat().st_mtime < cutoff:
                    path.unlink(missing_ok=True)
