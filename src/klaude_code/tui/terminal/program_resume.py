from __future__ import annotations

import asyncio
import base64
import contextlib
import fcntl
import hashlib
import os
import re
import select
import shutil
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

from klaude_code.log import DebugType, log_debug
from klaude_code.tui.terminal.tty_state import (
    pop_scrollback_cycle,
    push_scrollback_cycle,
    scrollback_write_in_flight,
    stdout_writable,
)

OSC7577_TOKEN_ENV = "OSC7577_TOKEN"
MAX_RECOMMENDED_BYTES = 2048
_RETRY_SECONDS = 0.08
_CLOSE_TIMEOUT_SECONDS = 0.5
_SYNC_CLEAR_TIMEOUT_SECONDS = 0.2
_TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{22,64}")
_INVALID_TEXT = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_PATH_SEPARATORS = tuple(sep for sep in {"/", os.sep, os.altsep} if sep is not None)

type _ResumeTarget = tuple[tuple[str, ...], str | None]


@dataclass(frozen=True, slots=True, repr=False, init=False)
class ResumeToken:
    _value: str

    def __init__(self, value: str) -> None:
        object.__setattr__(self, "_value", value)

    @property
    def value(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "<ResumeToken REDACTED>"

    __str__ = __repr__


def _token_value(token: str | ResumeToken | None) -> str | None:
    return token.value if isinstance(token, ResumeToken) else token


def is_valid_token(token: str | ResumeToken | None) -> bool:
    token = _token_value(token)
    return isinstance(token, str) and _TOKEN_PATTERN.fullmatch(token) is not None


def _has_path_separator(value: str) -> bool:
    return any(separator in value for separator in _PATH_SEPARATORS)


def _is_bare_name(value: str) -> bool:
    return bool(value) and not value.startswith("-") and not _has_path_separator(value)


def resolve_resume_executable(
    argv0: str | None = None,
    *,
    cwd: Path | None = None,
    path_env: str | None = None,
    virtual_env: str | None = None,
    sys_prefix: str | None = None,
    sys_base_prefix: str | None = None,
) -> str | None:
    raw = argv0 if argv0 is not None else (sys.argv[0] if sys.argv else "")
    if not raw or _INVALID_TEXT.search(raw):
        return None

    try:
        effective_cwd = (cwd or Path.cwd()).absolute()
        if path_env is None:
            path_env = os.pathsep.join(os.get_exec_path())
        search_path = (
            os.pathsep.join(str(effective_cwd / entry) for entry in path_env.split(os.pathsep)) if path_env else ""
        )
        absolute_search_path = (
            os.pathsep.join(entry for entry in path_env.split(os.pathsep) if entry and os.path.isabs(entry))
            if path_env
            else ""
        )
        if _has_path_separator(raw):
            launcher = raw
        else:
            found = shutil.which(raw, path=search_path) if _is_bare_name(raw) else None
            if found is None:
                return None
            launcher = found

        raw_abs = effective_cwd / launcher
        resolved = raw_abs.resolve()
        if not resolved.is_file() or not os.access(resolved, os.X_OK):
            return None
        virtual_env = os.environ.get("VIRTUAL_ENV") if virtual_env is None else virtual_env
        sys_prefix = sys.prefix if sys_prefix is None else sys_prefix
        sys_base_prefix = sys.base_prefix if sys_base_prefix is None else sys_base_prefix
        venv_root = (effective_cwd / virtual_env).resolve() if virtual_env else None
        if (venv_root is not None and (raw_abs.is_relative_to(venv_root) or resolved.is_relative_to(venv_root))) or (
            sys_prefix != sys_base_prefix and raw_abs.is_relative_to(sys_prefix)
        ):
            absolute = str(raw_abs)
            return absolute if not _INVALID_TEXT.search(absolute) else None

        name = raw_abs.name
        if _is_bare_name(name) and not _INVALID_TEXT.search(name) and absolute_search_path:
            found = shutil.which(name, path=absolute_search_path)
            if found and Path(found).resolve() == resolved:
                return name
        absolute = str(resolved)
        return absolute if not _INVALID_TEXT.search(absolute) else None
    except (OSError, ValueError):
        return None


def _validate_target(argv: Sequence[str], cwd: str | None) -> None:
    if not 1 <= len(argv) <= 64:
        raise ValueError("Resume argv must contain 1 to 64 elements")
    if not (_is_bare_name(argv[0]) or os.path.isabs(argv[0])):
        raise ValueError("Resume executable must be a command name or absolute path")
    if any(_INVALID_TEXT.search(arg) for arg in argv):
        raise ValueError("Resume argv must be valid UTF-8 without control characters")
    if cwd is not None and (not os.path.isabs(cwd) or _INVALID_TEXT.search(cwd)):
        raise ValueError("Resume cwd must be an absolute UTF-8 path without control characters")


def _encode(value: str) -> str:
    return base64.b64encode(value.encode("utf-8")).decode("ascii")


def build_resume_sequence(
    *,
    pid: int,
    timestamp: int,
    token: str | ResumeToken | None,
    argv: Sequence[str] | None = None,
    cwd: str | None = None,
    clear: bool = False,
) -> str:
    if type(pid) is not int or type(timestamp) is not int or pid <= 0 or timestamp <= 0:
        raise ValueError("Resume pid and timestamp must be positive integers")
    if not is_valid_token(token):
        raise ValueError("Invalid OSC 7577 token")
    body = f"pid={pid}:time={timestamp}"
    if clear:
        if argv is not None or cwd is not None:
            raise ValueError("A resume clear cannot include argv or cwd")
        body += ":clear=1"
    else:
        if argv is None:
            raise ValueError("Resume argv is required without clear")
        _validate_target(argv, cwd)
        body += ":argv=" + ",".join(_encode(arg) for arg in argv)
        if cwd is not None:
            body += f":cwd={_encode(cwd)}"
    mac = hashlib.sha256(f"{body}:{_token_value(token)}".encode()).hexdigest()
    return f"\x1b]7577;{body}:mac={mac}\x1b\\"


def _stream_fd(stream: TextIO) -> int | None:
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    return fd if type(fd) is int and fd >= 0 else None


def _write_resume_chunk(stream: TextIO, fd: int | None, payload: bytes, offset: int) -> int:
    if fd is None:
        # OSC 7577 is ASCII, so text write counts are also byte counts.
        written = stream.write(payload[offset:].decode("ascii"))
        if written:
            try:
                stream.flush()
            except Exception:
                log_debug("Program resume flush failed", debug_type=DebugType.TERMINAL)
        return written

    old_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    if not old_flags & os.O_NONBLOCK:
        fcntl.fcntl(fd, fcntl.F_SETFL, old_flags | os.O_NONBLOCK)
    try:
        return os.write(fd, memoryview(payload)[offset:])
    except BlockingIOError:
        return 0
    finally:
        if not old_flags & os.O_NONBLOCK:
            # Preserve the write count even if restoring the flags fails.
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETFL, old_flags)


def clear_resume_record_sync(
    *,
    token: str | ResumeToken | None,
    pid: int | None = None,
    stream: TextIO | None = None,
    clock: Callable[[], float] = time.time,
) -> bool:
    if not is_valid_token(token):
        return False
    if stream is None:
        stream = getattr(sys, "__stdout__", None) or sys.stdout
    try:
        if not stream.isatty() or not stream.writable():
            return False
        fd = _stream_fd(stream)
        if fd is not None and not select.select([], [fd], [], 0)[1]:
            return False
        payload = build_resume_sequence(
            pid=os.getpid() if pid is None else pid, timestamp=max(int(clock()), 1), token=token, clear=True
        ).encode("ascii")
        offset = 0
        deadline = time.monotonic() + _SYNC_CLEAR_TIMEOUT_SECONDS
        while offset < len(payload):
            written = _write_resume_chunk(stream, fd, payload, offset)
            if written:
                offset += written
                continue
            if offset == 0 or fd is None:
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([], [fd], [], remaining)[1]:
                return False
    except Exception:
        log_debug("Program resume clear failed", debug_type=DebugType.TERMINAL)
        return False
    return True


@dataclass(slots=True)
class _ResumeWrite:
    payload: bytes
    target: _ResumeTarget | None
    timestamp: int
    refresh_generation: int
    offset: int = 0


class ProgramResumeReporter:
    """Report the latest interactive session target using OSC 7577."""

    def __init__(
        self,
        stream: TextIO,
        *,
        token: str | ResumeToken,
        executable: str,
        vanilla: bool = False,
        debug: bool = False,
        pid: int | None = None,
        clock: Callable[[], float] = time.time,
        should_suppress: Callable[[], bool] | None = None,
    ) -> None:
        if not is_valid_token(token):
            raise ValueError("Invalid OSC 7577 token")
        self._stream = stream
        self._fd = _stream_fd(stream)
        self._token = token if isinstance(token, ResumeToken) else ResumeToken(token)
        self._executable = executable
        self._vanilla = vanilla
        self._debug = debug
        self._pid = os.getpid() if pid is None else pid
        self._clock = clock
        self._suppress_checks: list[Callable[[], bool]] = []
        if should_suppress is not None:
            self._suppress_checks.append(should_suppress)
        self._suppressed = False
        self._desired_target: _ResumeTarget | None = None
        self._last_sent_target: _ResumeTarget | None = None
        self._last_sent_time = 0
        self._refresh_generation = 0
        self._sent_refresh_generation = 0
        self._pending_write: _ResumeWrite | None = None
        self._holding_scrollback_cycle = False
        self._closed = False
        self._clear_on_close = False
        self._wake = asyncio.Event()
        self._worker = asyncio.create_task(self._send_loop())

    @classmethod
    def from_terminal(
        cls,
        *,
        token: str | ResumeToken | None,
        executable: str | None,
        vanilla: bool = False,
        debug: bool = False,
        should_suppress: Callable[[], bool] | None = None,
    ) -> ProgramResumeReporter | None:
        if token is None or not is_valid_token(token) or not executable:
            return None
        stream = getattr(sys, "__stdout__", None) or sys.stdout
        try:
            if not stream.isatty():
                return None
        except Exception:
            log_debug("Program resume TTY probe failed", debug_type=DebugType.TERMINAL)
            return None
        return cls(
            stream, token=token, executable=executable, vanilla=vanilla, debug=debug, should_suppress=should_suppress
        )

    def report_session(self, *, session_id: str | None, work_dir: Path | str | None, has_user_messages: bool) -> None:
        if self._closed or self._is_suppressed():
            return
        argv = [self._executable]
        if has_user_messages and session_id:
            argv.extend(("-r", session_id))
        if self._vanilla:
            argv.append("--vanilla")
        if self._debug:
            argv.append("--debug")
        target: _ResumeTarget | None
        try:
            cwd = os.path.abspath(str(work_dir)) if work_dir is not None else None
            _validate_target(argv, cwd)
        except (OSError, ValueError):
            target = None
        else:
            target = (tuple(argv), cwd)

        if target == self._desired_target:
            return
        self._desired_target = target
        self._wake.set()

    def force_refresh(self) -> None:
        if not self._closed and not self._is_suppressed() and self._desired_target is not None:
            self._refresh_generation += 1
            self._wake.set()

    def add_suppress_check(self, check: Callable[[], bool]) -> None:
        self._suppress_checks.append(check)

    def _is_suppressed(self) -> bool:
        return self._suppressed or any(check() for check in self._suppress_checks)

    def _release_scrollback_cycle(self) -> None:
        if self._holding_scrollback_cycle:
            self._holding_scrollback_cycle = False
            pop_scrollback_cycle()

    def suppress_writes(self) -> None:
        """Signal-safe write suppression; prevents any further OSC 7577 bytes."""
        self._suppressed = True
        self._desired_target = None
        self._clear_on_close = False

    async def close(self, *, clear: bool) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if clear and not self._is_suppressed():
                self._clear_on_close = True
                self._desired_target = None
                self._wake.set()
                _, unfinished = await asyncio.wait({self._worker}, timeout=_CLOSE_TIMEOUT_SECONDS)
                if unfinished:
                    log_debug("Program resume clear timed out", debug_type=DebugType.TERMINAL)
        finally:
            self._worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._worker
            self._pending_write = None
            self._release_scrollback_cycle()

    async def _send_loop(self) -> None:
        try:
            while not self._is_suppressed():
                await self._wake.wait()
                self._wake.clear()
                while not self._is_suppressed() and self._has_write_to_send():
                    if self._try_write():
                        continue
                    with contextlib.suppress(TimeoutError):
                        await asyncio.wait_for(self._wake.wait(), timeout=_RETRY_SECONDS)
                    self._wake.clear()
                if self._closed:
                    return
        finally:
            self._pending_write = None
            self._release_scrollback_cycle()

    def _has_write_to_send(self) -> bool:
        return (
            self._pending_write is not None
            or self._clear_on_close
            or self._desired_target != self._last_sent_target
            or (self._desired_target is not None and self._refresh_generation != self._sent_refresh_generation)
        )

    def _try_write(self) -> bool:
        if self._is_suppressed() or not stdout_writable():
            return False
        pending = self._pending_write
        if pending is None:
            if scrollback_write_in_flight():
                return False
            now = int(self._clock())
            if self._last_sent_time > 0 and self._last_sent_time - now > 30:
                return False
            timestamp = max(now, self._last_sent_time, 1)
            target = self._desired_target
            argv, cwd = target if target is not None else (None, None)
            sequence = build_resume_sequence(
                pid=self._pid, timestamp=timestamp, token=self._token, argv=argv, cwd=cwd, clear=target is None
            )
            if self._last_sent_target is not None and len(sequence) > MAX_RECOMMENDED_BYTES:
                target = None
                sequence = build_resume_sequence(pid=self._pid, timestamp=timestamp, token=self._token, clear=True)
            pending = _ResumeWrite(sequence.encode("ascii"), target, timestamp, self._refresh_generation)

        if self._is_suppressed():
            return False
        try:
            pending.offset += _write_resume_chunk(self._stream, self._fd, pending.payload, pending.offset)
        except Exception:
            log_debug("Program resume write failed", debug_type=DebugType.TERMINAL)
            return False
        if pending.offset < len(pending.payload):
            if pending.offset:
                self._pending_write = pending
                if not self._holding_scrollback_cycle:
                    push_scrollback_cycle()
                    self._holding_scrollback_cycle = True
            return False

        self._pending_write = None
        self._release_scrollback_cycle()
        self._last_sent_target = pending.target
        self._last_sent_time = pending.timestamp
        if pending.target is None:
            self._clear_on_close = False
        else:
            self._sent_refresh_generation = pending.refresh_generation
        return True
