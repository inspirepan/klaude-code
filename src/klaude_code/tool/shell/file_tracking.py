"""Best-effort file-tracker updates inferred from a shell command.

The Bash tool cannot know which files a command touched, so it guesses from the argv of a
few well-known tools. Complex shell scripts are deliberately
not interpreted: a miss just means the tracker keeps a slightly stale entry, which is
recoverable, whereas guessing wrongly would report edits that never happened.

This lives outside ``BashTool.call_with_args`` so the argv heuristics can be exercised
without spawning a subprocess.
"""

from __future__ import annotations

import contextlib
import os
import shlex
from pathlib import Path

from klaude_code.protocol.models import FileStatus
from klaude_code.tool.core.context import FileTracker
from klaude_code.tool.file._read_core import hash_file_content_sha256 as hash_file_content_sha256

_RG_VALUE_OPTIONS = {
    "--after-context",
    "--before-context",
    "--color",
    "--colors",
    "--context",
    "--context-separator",
    "--dfa-size-limit",
    "--encoding",
    "--engine",
    "--field-context-separator",
    "--field-match-separator",
    "--file",
    "--glob",
    "--hostname-bin",
    "--hyperlink-format",
    "--iglob",
    "--ignore-file",
    "--max-columns",
    "--max-count",
    "--max-depth",
    "--max-filesize",
    "--path-separator",
    "--pre",
    "--pre-glob",
    "--regex-size-limit",
    "--regexp",
    "--replace",
    "--sort",
    "--sortr",
    "--threads",
    "--type",
    "--type-add",
    "--type-clear",
    "--type-not",
}
_RG_SHORT_VALUE_OPTIONS = frozenset("ABCEefgjMmrtT")
_RG_PATTERN_OPTIONS = {"--regexp", "--file"}
_RG_FILE_LISTING_OPTIONS = {"--files", "--files-with-matches", "--files-without-match"}
_HEAD_TAIL_VALUE_OPTIONS = {"-n", "-c", "--lines", "--bytes"}


def _read_operands(command: str, argv: list[str]) -> list[str]:
    paths: list[str] = []
    explicit_pattern = False
    end_of_options = False
    args = iter(argv)
    for arg in args:
        if arg in {"&&", "||", "|", ";", "&", ">", ">>", "<"}:
            break
        if arg == "--" and not end_of_options:
            end_of_options = True
        elif not end_of_options and arg.startswith("-") and arg != "-":
            if command == "rg":
                if arg.startswith("--"):
                    option, equals, _ = arg.partition("=")
                    if option in _RG_FILE_LISTING_OPTIONS:
                        return []
                    explicit_pattern |= option in _RG_PATTERN_OPTIONS
                    if option in _RG_VALUE_OPTIONS and not equals:
                        next(args, None)
                else:
                    for index, short_option in enumerate(arg[1:], start=1):
                        if short_option == "l":
                            return []
                        if short_option in _RG_SHORT_VALUE_OPTIONS:
                            explicit_pattern |= short_option in {"e", "f"}
                            if index == len(arg) - 1:
                                next(args, None)
                            break
            elif command in {"head", "tail"} and arg in _HEAD_TAIL_VALUE_OPTIONS:
                next(args, None)
        else:
            paths.append(arg)

    if command == "rg" and not explicit_pattern:
        paths = paths[1:]
    return [path for path in paths if path and path != "-"]


def resolve_in_dir(base_dir: str, path: str) -> str:
    """Resolve `path` against `base_dir`, leaving already-absolute paths alone."""
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(base_dir, path))


class ShellFileTracker:
    """Applies best-effort tracker updates for files a shell command likely touched."""

    def __init__(self, file_tracker: FileTracker, work_dir: Path) -> None:
        self._file_tracker = file_tracker
        self._work_dir = work_dir

    def update_from_command(self, command: str) -> None:
        """Inspect `command` and record any files it probably read or wrote."""
        try:
            argv = shlex.split(command, posix=True)
        except ValueError:
            return
        if not argv:
            return

        # Handle common patterns like: cd subdir && cat file
        base_dir = str(self._work_dir)
        while len(argv) >= 4 and argv[0] == "cd" and argv[2] == "&&":
            dest = argv[1]
            if dest != "-":
                base_dir = resolve_in_dir(base_dir, dest)
            argv = argv[3:]
            if not argv:
                return

        cmd0 = argv[0]
        if cmd0 in {"cat", "head", "tail", "rg"}:
            paths = _read_operands(cmd0, argv[1:])
            self.track_files_read(paths, base_dir=base_dir)
            return

        if cmd0 == "sed":
            # Support: sed [-i ...] 's/old/new/' file1 [file2 ...]
            # and: sed -n 'Np' file
            saw_script = False
            file_paths: list[str] = []
            for a in argv[1:]:
                if not a:
                    continue
                if a == "--":
                    continue
                if a.startswith("-") and not saw_script:
                    continue
                if not saw_script and (a.startswith("s/") or a.startswith("s|") or a.endswith("p")):
                    saw_script = True
                    continue
                if saw_script and not a.startswith("-"):
                    file_paths.append(a)

            if file_paths:
                self.track_files_written(file_paths, base_dir=base_dir)
            return

        if cmd0 == "mv":
            # Support: mv [opts] src... dest
            operands: list[str] = []
            end_of_opts = False
            for a in argv[1:]:
                if not end_of_opts and a == "--":
                    end_of_opts = True
                    continue
                if not end_of_opts and a.startswith("-"):
                    continue
                operands.append(a)
            if len(operands) < 2:
                return
            self.track_mv(operands[:-1], operands[-1], base_dir=base_dir)
            return

    def track_files_read(self, file_paths: list[str], *, base_dir: str) -> None:
        for p in file_paths:
            abs_path = resolve_in_dir(base_dir, p)
            if not Path(abs_path).is_file():
                continue
            sha = hash_file_content_sha256(abs_path)
            if sha is None:
                continue
            self._record(abs_path, sha, self._file_tracker.get(abs_path))

    def track_files_written(self, file_paths: list[str], *, base_dir: str) -> None:
        # Same as read tracking, but intentionally kept separate for clarity.
        self.track_files_read(file_paths, base_dir=base_dir)

    def track_mv(self, src_paths: list[str], dest_path: str, *, base_dir: str) -> None:
        abs_dest = resolve_in_dir(base_dir, dest_path)
        dest_is_dir = os.path.isdir(abs_dest)

        for src in src_paths:
            abs_src = resolve_in_dir(base_dir, src)
            abs_new = os.path.join(abs_dest, os.path.basename(abs_src)) if dest_is_dir else abs_dest

            # Remove old entry if present.
            existing = self._file_tracker.pop(abs_src, None)

            if not os.path.exists(abs_new) or os.path.isdir(abs_new):
                continue

            sha = hash_file_content_sha256(abs_new)
            if sha is None:
                continue
            self._record(abs_new, sha, existing)

    def _record(self, abs_path: str, sha: str, existing: FileStatus | None) -> None:
        """Store a tracker entry, carrying over classification flags from `existing`."""
        with contextlib.suppress(Exception):
            stat = Path(abs_path).stat()
            self._file_tracker[abs_path] = FileStatus(
                mtime=stat.st_mtime,
                mtime_ns=stat.st_mtime_ns,
                ctime_ns=stat.st_ctime_ns,
                size=stat.st_size,
                content_sha256=sha,
                is_memory=existing.is_memory if existing else False,
                is_skill=existing.is_skill if existing else False,
                skill_attachment_source=None,
                is_directory=existing.is_directory if existing else False,
            )
