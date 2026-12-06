"""Shared file I/O, tracking, hashing, and pre-flight verification for file tools."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import unicodedata
from codecs import BOM_UTF8, BOM_UTF16_LE
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TextIO

from klaude_code.const import (
    BLOCKED_DEVICE_PATHS,
    EDIT_MAX_FILE_SIZE,
    ProjectPaths,
    project_key_from_path,
)
from klaude_code.protocol.models import FileStatus
from klaude_code.tool.core.context import FileTracker, ToolContext

_IMAGE_MIME_TYPES: dict[str, str] = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


def _detect_encoding(path: str) -> str:
    """Detect file encoding by checking for UTF-16LE BOM."""
    try:
        with open(path, "rb") as f:
            if f.read(2) == BOM_UTF16_LE:
                return "utf-16-le"
    except OSError:
        pass
    return "utf-8"


def open_text(path: str) -> TextIO:
    """Open a file with the decoding and newline rules used for content hashes."""
    return open(path, encoding=_detect_encoding(path), errors="replace")


def hash_text_sha256(content: str) -> str:
    """Return SHA-256 for the given text content encoded as UTF-8."""
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def normalize_newlines(content: str) -> str:
    return content.replace("\r\n", "\n").replace("\r", "\n")


@dataclass(frozen=True)
class TextFileFormat:
    encoding: str = "utf-8"
    newline: str = "\n"
    bom: bytes = b""

    def hash_content(self, content: str) -> str:
        # Read hashes normalized text with the decoded BOM, when present.
        return hash_text_sha256(f"\ufeff{content}" if self.bom else content)

    def write(self, path: str, content: str) -> None:
        target = Path(path)
        data = self.bom + content.replace("\n", self.newline).encode(self.encoding)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


@dataclass(frozen=True)
class EditableTextFile:
    content: str
    format: TextFileFormat


def read_editable_text(path: str, *, errors: str = "replace") -> EditableTextFile:
    """Read editable text while retaining its encoding, BOM and newline style."""
    data = Path(path).read_bytes()
    encoding = "utf-8"
    bom = b""
    if data.startswith(BOM_UTF16_LE):
        bom = BOM_UTF16_LE
        encoding = "utf-16-le"
    elif data.startswith(BOM_UTF8):
        bom = BOM_UTF8
    content = data[len(bom) :].decode(encoding, errors=errors)
    crlf = content.count("\r\n")
    newline = "\r\n" if crlf > content.count("\n") - crlf else "\n"
    return EditableTextFile(normalize_newlines(content), TextFileFormat(encoding, newline, bom))


def is_supported_image_file(file_path: str) -> bool:
    return Path(file_path).suffix.lower() in _IMAGE_MIME_TYPES


def image_mime_type(file_path: str) -> str:
    suffix = Path(file_path).suffix.lower()
    mime_type = _IMAGE_MIME_TYPES.get(suffix)
    if mime_type is None:
        raise ValueError(f"Unsupported image file extension: {suffix}")
    return mime_type


def session_images_dir(context: ToolContext) -> Path:
    images_dir = ProjectPaths(project_key=project_key_from_path(context.work_dir)).images_dir(context.session_id)
    images_dir.mkdir(parents=True, exist_ok=True)
    return images_dir


def hash_file_content_sha256(file_path: str) -> str | None:
    """Hash text as Read decodes it, and images as raw bytes."""
    try:
        if is_supported_image_file(file_path):
            with open(file_path, "rb") as f:
                return hashlib.file_digest(f, "sha256").hexdigest()

        hasher = hashlib.sha256()
        with open_text(file_path) as f:
            while chunk := f.read(64 * 1024):
                hasher.update(chunk.encode("utf-8"))
        return hasher.hexdigest()
    except OSError:
        return None


def track_file_access(
    file_tracker: FileTracker | None,
    file_path: str,
    *,
    content_sha256: str | None = None,
    is_memory: bool = False,
    is_skill: bool = False,
    read_complete: bool = False,
    stat: os.stat_result | None = None,
    existing: FileStatus | None = None,
) -> None:
    if file_tracker is None or not os.path.exists(file_path) or os.path.isdir(file_path):
        return
    with contextlib.suppress(Exception):
        prev = existing if existing is not None else file_tracker.get(file_path)
        is_mem = is_memory or (prev.is_memory if prev else False)
        is_skill_file = is_skill or (prev.is_skill if prev else False)
        is_dir = prev.is_directory if prev else False
        stat_result = stat if stat is not None else Path(file_path).stat()
        file_tracker[file_path] = FileStatus(
            mtime=stat_result.st_mtime,
            mtime_ns=stat_result.st_mtime_ns,
            ctime_ns=stat_result.st_ctime_ns,
            size=stat_result.st_size,
            content_sha256=content_sha256,
            is_memory=is_mem,
            is_skill=is_skill_file,
            skill_attachment_source=None,
            is_directory=is_dir,
            read_complete=read_complete,
        )


_FILE_MUTATION_LOCKS: dict[tuple[int, str], tuple[asyncio.Lock, int]] = {}
_DIR_CASE_INSENSITIVE_CACHE: dict[str, bool] = {}


def _is_dir_case_insensitive(directory: str) -> bool:
    cached = _DIR_CASE_INSENSITIVE_CACHE.get(directory)
    if cached is not None:
        return cached
    result = os.name == "nt"
    if not result:
        try:
            root_dev = os.stat(directory).st_dev
        except OSError:
            root_dev = None
        probe = directory
        while probe and probe != os.path.dirname(probe):
            if root_dev is not None:
                try:
                    if os.stat(probe).st_dev != root_dev:
                        break
                except OSError:
                    break
            name = os.path.basename(probe)
            swapped = name.swapcase()
            if swapped and swapped != name:
                alt = os.path.join(os.path.dirname(probe), swapped)
                try:
                    result = os.path.exists(alt) and os.path.samefile(probe, alt)
                except OSError:
                    result = False
                break
            probe = os.path.dirname(probe)
    if len(_DIR_CASE_INSENSITIVE_CACHE) >= 256:
        _DIR_CASE_INSENSITIVE_CACHE.clear()
    _DIR_CASE_INSENSITIVE_CACHE[directory] = result
    return result


def _canonical_lock_key(file_path: str) -> str:
    """Compute a stable lock key consistent across symlinks, case-insensitive volumes, and pre/post creation."""
    try:
        resolved = os.path.realpath(file_path)
    except OSError:
        resolved = str(Path(file_path))

    # Walk up to nearest existing directory to probe volume case-sensitivity once.
    probe = resolved if os.path.isdir(resolved) else os.path.dirname(resolved)
    while probe and probe != os.path.dirname(probe) and not os.path.isdir(probe):
        probe = os.path.dirname(probe)
    if probe and os.path.isdir(probe) and _is_dir_case_insensitive(probe):
        return resolved.casefold()
    return os.path.normcase(resolved)


@contextlib.asynccontextmanager
async def with_file_mutation_lock(file_path: str) -> AsyncIterator[None]:
    """Serialize mutations targeting the same physical file while allowing cross-file parallelism."""
    loop_id = id(asyncio.get_running_loop())
    map_key = (loop_id, _canonical_lock_key(file_path))
    entry = _FILE_MUTATION_LOCKS.get(map_key)
    if entry is None:
        lock = asyncio.Lock()
        _FILE_MUTATION_LOCKS[map_key] = (lock, 1)
    else:
        lock, refcount = entry
        _FILE_MUTATION_LOCKS[map_key] = (lock, refcount + 1)

    try:
        async with lock:
            yield
    finally:
        current = _FILE_MUTATION_LOCKS.get(map_key)
        if current is not None:
            cur_lock, cur_count = current
            if cur_count <= 1:
                _FILE_MUTATION_LOCKS.pop(map_key, None)
            else:
                _FILE_MUTATION_LOCKS[map_key] = (cur_lock, cur_count - 1)


@contextlib.asynccontextmanager
async def with_file_mutation_locks(file_paths: Sequence[str]) -> AsyncIterator[None]:
    """Acquire file mutation locks for multiple paths in deterministic sorted order."""
    loop_id = id(asyncio.get_running_loop())
    unique_keys = sorted({_canonical_lock_key(p) for p in file_paths})
    acquired: list[tuple[tuple[int, str], asyncio.Lock]] = []
    try:
        for key in unique_keys:
            map_key = (loop_id, key)
            entry = _FILE_MUTATION_LOCKS.get(map_key)
            if entry is None:
                lock = asyncio.Lock()
                _FILE_MUTATION_LOCKS[map_key] = (lock, 1)
            else:
                lock, refcount = entry
                _FILE_MUTATION_LOCKS[map_key] = (lock, refcount + 1)
            try:
                await lock.acquire()
            except BaseException:
                cur = _FILE_MUTATION_LOCKS.get(map_key)
                if cur is not None:
                    c_lock, c_count = cur
                    if c_count <= 1:
                        _FILE_MUTATION_LOCKS.pop(map_key, None)
                    else:
                        _FILE_MUTATION_LOCKS[map_key] = (c_lock, c_count - 1)
                raise
            acquired.append((map_key, lock))
        yield
    finally:
        for map_key, lock in reversed(acquired):
            lock.release()
            cur = _FILE_MUTATION_LOCKS.get(map_key)
            if cur is not None:
                c_lock, c_count = cur
                if c_count <= 1:
                    _FILE_MUTATION_LOCKS.pop(map_key, None)
                else:
                    _FILE_MUTATION_LOCKS[map_key] = (c_lock, c_count - 1)


async def run_shielded_in_thread[T](fn: Callable[[], T]) -> tuple[T, bool]:
    """Run a disk write in a worker thread, finishing it cleanly even across repeated cancellations."""
    task = asyncio.create_task(asyncio.to_thread(fn))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    return task.result(), cancelled


_UNICODE_PUNCT_MAP = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
        "\u2010": "-",
        "\u2011": "-",
        "\u2012": "-",
        "\u2013": "-",
        "\u2014": "-",
        "\u2015": "-",
        "\u2212": "-",
        "\u00a0": " ",
        "\u2002": " ",
        "\u2003": " ",
        "\u2004": " ",
        "\u2005": " ",
        "\u2006": " ",
        "\u2007": " ",
        "\u2008": " ",
        "\u2009": " ",
        "\u200a": " ",
        "\u202f": " ",
        "\u205f": " ",
        "\u3000": " ",
    }
)


def normalize_unicode_punctuation(text: str) -> str:
    """Normalize curly quotes, typographic dashes, and special Unicode spaces to ASCII."""
    return text.translate(_UNICODE_PUNCT_MAP)


def resolve_existing_read_path(file_path: str) -> str:
    """Recover common macOS/Unicode path variants when the exact path does not exist.

    Only recovers when the variants resolve to a single unambiguous physical target,
    and returns the realpath of the recovered target so symlink checks remain sound.
    """
    if os.path.exists(file_path):
        return file_path

    candidates: list[str] = []
    base = file_path
    if base.startswith("@") and len(base) > 1:
        candidates.append(base[1:])

    forms = [base, *candidates]
    for candidate in list(forms):
        nfc = unicodedata.normalize("NFC", candidate)
        nfd = unicodedata.normalize("NFD", candidate)
        for variant in (
            nfc,
            nfd,
            candidate.replace(" AM", "\u202fAM").replace(" PM", "\u202fPM"),
            candidate.replace("'", "\u2019"),
            nfc.replace(" AM", "\u202fAM").replace(" PM", "\u202fPM"),
            nfd.replace(" AM", "\u202fAM").replace(" PM", "\u202fPM"),
        ):
            if variant != candidate and variant not in candidates:
                candidates.append(variant)

    unique_targets: dict[tuple[int, int] | str, str] = {}
    for candidate in candidates:
        if not os.path.exists(candidate):
            continue
        try:
            st = os.stat(candidate)
            identity: tuple[int, int] | str = (st.st_dev, st.st_ino)
        except OSError:
            identity = os.path.realpath(candidate)
        if identity not in unique_targets:
            try:
                unique_targets[identity] = os.path.realpath(candidate)
            except OSError:
                unique_targets[identity] = candidate

    if len(unique_targets) == 1:
        return next(iter(unique_targets.values()))
    return file_path


def is_blocked_device_path(file_path: str) -> bool:
    """Check if file_path is a device path that would hang the process."""
    if file_path in BLOCKED_DEVICE_PATHS:
        return True
    # /proc/self/fd/0-2 and /proc/<pid>/fd/0-2 are Linux aliases for stdio
    return file_path.startswith("/proc/") and (
        file_path.endswith("/fd/0") or file_path.endswith("/fd/1") or file_path.endswith("/fd/2")
    )


async def load_and_verify_tracked_file(
    file_tracker: FileTracker,
    file_path: str,
    *,
    action: Literal["edit", "overwrite"] = "edit",
    max_bytes: int = EDIT_MAX_FILE_SIZE,
) -> EditableTextFile | str:
    """Verify size, prior-read status, and absence of external changes, returning the file or an error message."""
    try:
        file_size = Path(file_path).stat().st_size
    except OSError:
        file_size = 0
    if file_size > max_bytes:
        size_mb = file_size / (1024 * 1024)
        limit_mb = max_bytes / (1024 * 1024)
        if action == "edit":
            return (
                f"<tool_use_error>File is too large to edit ({size_mb:.0f}MB). "
                f"Maximum editable file size is {limit_mb:.0f}MB.</tool_use_error>"
            )
        return (
            f"<tool_use_error>File is too large to overwrite ({size_mb:.0f}MB). "
            f"Maximum file size is {limit_mb:.0f}MB.</tool_use_error>"
        )

    tracked_status = file_tracker.get(file_path)
    if tracked_status is None:
        return "File has not been read yet. Read it first before writing to it."

    try:
        original = await asyncio.to_thread(read_editable_text, file_path)
    except OSError:
        if action == "edit":
            return "File has not been read yet. Read it first before writing to it."
        original = None

    external_mod_error = (
        "File has been modified externally. Either by user or a linter. Read it first before writing to it."
    )
    if original is not None and tracked_status.content_sha256 is not None:
        if original.format.hash_content(original.content) != tracked_status.content_sha256:
            return external_mod_error
    else:
        # Backward-compat: old sessions only stored mtime, or read failed.
        try:
            current_mtime = Path(file_path).stat().st_mtime
        except OSError:
            current_mtime = tracked_status.mtime
        if current_mtime != tracked_status.mtime:
            return external_mod_error

    return original if original is not None else EditableTextFile("", TextFileFormat())
