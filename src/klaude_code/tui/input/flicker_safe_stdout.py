"""Serialize scrollback, prompt redraws, and terminal handoffs on one output."""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import os
import stat
import sys
import threading
import time
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Generator
from typing import Any, TextIO, cast

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app_or_none
from prompt_toolkit.data_structures import Size
from prompt_toolkit.output import Output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.patch_stdout import StdoutProxy

from klaude_code.tui.terminal import tty_state
from klaude_code.tui.terminal.tty_state import stdout_writable

# DEC mode 2026 — synchronized output / "atomic update".
_SYNC_BEGIN = "\x1b[?2026h"
_SYNC_END = "\x1b[?2026l"

# Cap how long we wait for the CPR response inside the sync block. Modern
# terminals typically respond in <10ms; we time out conservatively so a
# misbehaving terminal can't stall the prompt. Keep this short: while a
# write cycle is in flight the renderer defers redraws, so every ms spent
# here delays the next visible frame (though key events keep flowing).
_CPR_WAIT_TIMEOUT_S = 0.05

# When the terminal stops draining the pty (occluded window, renderer stall),
# hold the write cycle in an awaitable wait instead of letting the erase/write
# block the event loop. Capped so a permanently wedged terminal still makes
# (blocking) progress eventually rather than buffering output forever.
_TTY_WRITABLE_POLL_INTERVAL_S = 0.05
_TTY_WRITABLE_WAIT_MAX_S = 30.0

# Cap the scrollback payload written inside a single erase/write/redraw
# cycle. A large tool result (diff, bash output) written as one frame keeps
# the bottom UI erased — and the DEC 2026 frame open — for the whole drain,
# so a slow terminal presents the erased state (input box and queue list
# gone). Splitting on line boundaries restores the bottom UI between frames
# and keeps each synchronized frame short.
_FRAME_MAX_CHARS = 8192


async def _wait_for_tty_writable() -> None:
    if stdout_writable():
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TTY_WRITABLE_WAIT_MAX_S
    while loop.time() < deadline:
        await asyncio.sleep(_TTY_WRITABLE_POLL_INTERVAL_S)
        if stdout_writable():
            return


async def _wait_for_renderer_tail_drained() -> None:
    """Hold until any partially-written renderer frame finishes draining.

    A write cycle starting while a renderer flush tail is pending would
    interleave the erase sequence into the middle of that frame's escape
    sequences. The tail drains via a loop writer callback; give up after
    the shared deadline and force it out blockingly so a wedged terminal
    still makes progress.
    """
    if not tty_state.renderer_tail_pending():
        return
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _TTY_WRITABLE_WAIT_MAX_S
    while loop.time() < deadline:
        await asyncio.sleep(_TTY_WRITABLE_POLL_INTERVAL_S)
        if not tty_state.renderer_tail_pending():
            return
    drain_renderer_tail_blocking()


def _split_write_frames(text: str, max_chars: int = _FRAME_MAX_CHARS) -> list[str]:
    """Split a coalesced scrollback payload into per-cycle frames.

    Frames break only on line boundaries: the redraw between cycles paints
    the bottom UI at the cursor row, so a frame must not end mid-line. A
    single line longer than ``max_chars`` stays whole (the non-blocking
    drain still protects the event loop for oversized frames).
    """
    if len(text) <= max_chars:
        return [text]
    frames: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in text.splitlines(keepends=True):
        if current and current_len + len(line) > max_chars:
            frames.append("".join(current))
            current = []
            current_len = 0
        current.append(line)
        current_len += len(line)
    if current:
        frames.append("".join(current))
    return frames


def _write_fd_blocking(fd: int, view: memoryview, offset: int) -> None:
    """Write the remainder of ``view`` with a blocking fd, restoring flags."""
    old_flags: int | None
    try:
        old_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, old_flags & ~os.O_NONBLOCK)
    except OSError:
        old_flags = None
    try:
        while offset < len(view):
            offset += os.write(fd, view[offset:])
    finally:
        if old_flags is not None:
            with contextlib.suppress(OSError):
                fcntl.fcntl(fd, fcntl.F_SETFL, old_flags)


async def _await_fd_writable(fd: int, timeout: float) -> None:
    """Suspend until ``fd`` signals writability (or the timeout elapses).

    Event-driven rather than a fixed-interval poll: a pty buffer holds only
    a few KB, so sleeping 50ms per refill caps throughput at ~100KB/s and
    visibly paces large scrollback payloads (session-resume replay).
    Falls back to a single short sleep when the loop cannot watch the fd.
    """
    loop = asyncio.get_running_loop()
    future: asyncio.Future[None] = loop.create_future()

    def _on_writable() -> None:
        if not future.done():
            future.set_result(None)

    try:
        loop.add_writer(fd, _on_writable)
    except (NotImplementedError, OSError):
        await asyncio.sleep(_TTY_WRITABLE_POLL_INTERVAL_S)
        return
    try:
        await asyncio.wait([future], timeout=timeout)
    finally:
        with contextlib.suppress(Exception):
            loop.remove_writer(fd)


async def _write_fd_nonblocking(fd: int, payload: bytes) -> None:
    """Write ``payload`` to ``fd`` without ever blocking the event loop.

    ``stdout_writable()`` before a cycle only proves the pty buffer has
    *some* room; a multi-KB payload can still block mid-write when the
    terminal drains slowly — with the bottom UI already erased. Toggle
    ``O_NONBLOCK`` around each ``os.write`` so partial writes return
    immediately, and await writability between attempts. On cancellation,
    hand the remaining bytes to the per-fd non-blocking tail queue so
    cancelling a write never blocks the event loop or drops ordering.
    After ``_TTY_WRITABLE_WAIT_MAX_S`` (or if flag manipulation fails)
    fall back to a blocking write so a wedged terminal still makes
    progress eventually instead of buffering output forever.
    """
    if not payload:
        return
    initial_identity = _fd_identity(fd)
    if initial_identity is None:
        return
    loop = asyncio.get_running_loop()
    existing = _get_live_fd_queue(fd)
    if existing is not None and existing.pending:
        existing.enqueue(payload, loop, allow_blocking_fallback=False)
        return
    view = memoryview(payload)
    offset = 0
    total = len(view)
    deadline = loop.time() + _TTY_WRITABLE_WAIT_MAX_S
    while offset < total:
        if _fd_identity(fd) != initial_identity:
            return
        try:
            old_flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, old_flags | os.O_NONBLOCK)
            try:
                written = os.write(fd, view[offset:])
            except BlockingIOError:
                written = 0
            finally:
                fcntl.fcntl(fd, fcntl.F_SETFL, old_flags)
        except OSError:
            break
        refreshed = _fd_identity(fd)
        if refreshed is not None:
            initial_identity = refreshed
        offset += written
        if offset >= total:
            return
        if written == 0:
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            try:
                await _await_fd_writable(fd, remaining)
            except asyncio.CancelledError:
                if _fd_identity(fd) == initial_identity:
                    _enqueue_fd_tail(fd, bytes(view[offset:]), loop, allow_blocking_fallback=False)
                raise
    if _fd_identity(fd) == initial_identity:
        _write_fd_blocking(fd, view, offset)


def _take_output_flush_payload(output: object) -> tuple[int, bytes] | None:
    buffer = getattr(output, "_buffer", None)
    if not isinstance(buffer, list) or not buffer:
        return None
    fileno = getattr(output, "fileno", None)
    get_encoding = getattr(output, "encoding", None)
    if fileno is None or get_encoding is None:
        return None
    try:
        fd = int(fileno())
        encoding = str(get_encoding() or "utf-8")
    except Exception:
        return None
    data = "".join(cast("list[str]", buffer))
    buffer.clear()
    return fd, data.encode(encoding, "replace")


def _enqueue_output_nonblocking(output: object, *, flush: Callable[[], None] | None = None) -> None:
    """Queue buffered output bytes onto the non-blocking fd writer without awaiting."""
    payload = _take_output_flush_payload(output)
    if payload is None:
        flush = flush or getattr(output, "flush", None)
        if flush is not None:
            with contextlib.suppress(Exception):
                flush()
        return
    fd, data = payload
    loop: asyncio.AbstractEventLoop | None = None
    with contextlib.suppress(RuntimeError):
        loop = asyncio.get_running_loop()
    _enqueue_fd_tail(fd, data, loop, allow_blocking_fallback=False)


async def _flush_output_nonblocking(output: object, *, flush: Callable[[], None] | None = None) -> None:
    """Drain the prompt_toolkit output buffer without blocking the loop.

    Mirrors ``Vt100_Output.flush`` (join ``_buffer``, encode with
    ``replace``) but hands the bytes to :func:`_write_fd_nonblocking`.
    Falls back to the stock blocking ``flush()`` when the output does not
    have the expected Vt100 shape (plain-text outputs in tests, no fd).
    """
    payload = _take_output_flush_payload(output)
    if payload is None:
        flush = flush or getattr(output, "flush", None)
        if flush is not None:
            with contextlib.suppress(Exception):
                flush()
        return
    fd, data = payload
    await _write_fd_nonblocking(fd, data)


# Cap the renderer-tail buffer. Under a stalled tty pt keeps rendering
# (key presses append a few KB per frame); past this we drain blockingly —
# the old behavior — rather than buffer without bound.
_RENDERER_TAIL_MAX_BYTES = 1024 * 1024


type _FdIdentity = tuple[int, int, int, int]


def _fd_identity(fd: int) -> _FdIdentity | None:
    try:
        st = os.fstat(fd)
    except OSError:
        return None
    # On macOS XNU, closing and recreating a pipe can recycle the same kernel
    # slab st_ino. Reading a pipe never modifies st_ctime_ns, whereas creating
    # a new pipe assigns a fresh nanosecond timestamp; we refresh the stored
    # stamp after every write we perform.
    ctime_ns = st.st_ctime_ns if stat.S_ISFIFO(st.st_mode) else 0
    return (st.st_dev, st.st_ino, st.st_mode, ctime_ns)


class _NonblockingFdQueue:
    """Per-fd FIFO tail drained via event-loop writability callbacks."""

    def __init__(self, fd: int, identity: _FdIdentity) -> None:
        self.fd = fd
        self._identity = identity
        self.pending = bytearray()
        self._sync_tail_bytes = 0
        self._writer_registered = False
        self._loop: asyncio.AbstractEventLoop | None = None

    def is_alive(self) -> bool:
        return _fd_identity(self.fd) == self._identity

    def enqueue(
        self,
        data: bytes,
        loop: asyncio.AbstractEventLoop | None = None,
        *,
        allow_blocking_fallback: bool = True,
    ) -> None:
        if not data:
            return
        if not self.is_alive():
            self.discard()
            return
        self.pending.extend(data)
        if allow_blocking_fallback:
            self._sync_tail_bytes += len(data)
        if loop is not None:
            self._loop = loop
        elif self._loop is None:
            with contextlib.suppress(RuntimeError):
                self._loop = asyncio.get_running_loop()
        self.drain(allow_blocking_fallback=allow_blocking_fallback)

    def _drain_from_loop(self) -> None:
        self.drain(allow_blocking_fallback=False)

    def drain(self, *, allow_blocking_fallback: bool = True) -> None:
        if not self.is_alive():
            self.discard()
            return
        try:
            while self.pending:
                old_flags = fcntl.fcntl(self.fd, fcntl.F_GETFL)
                fcntl.fcntl(self.fd, fcntl.F_SETFL, old_flags | os.O_NONBLOCK)
                try:
                    written = os.write(self.fd, self.pending)
                except BlockingIOError:
                    written = 0
                finally:
                    fcntl.fcntl(self.fd, fcntl.F_SETFL, old_flags)
                refreshed = _fd_identity(self.fd)
                if refreshed is not None:
                    self._identity = refreshed
                if written == 0:
                    break
                del self.pending[:written]
                self._sync_tail_bytes = min(self._sync_tail_bytes, len(self.pending))
        except OSError:
            # Closed/broken fd or failed flag manipulation.
            if allow_blocking_fallback and self.is_alive():
                self.drain_blocking()
            else:
                self.discard()
            return
        if not self.pending:
            self._sync_tail_bytes = 0
            self._unpark()
            return
        if allow_blocking_fallback and self._sync_tail_bytes > _RENDERER_TAIL_MAX_BYTES:
            self.drain_blocking()
            return
        self._park(allow_blocking_fallback=allow_blocking_fallback)

    def _park(self, *, allow_blocking_fallback: bool = True) -> None:
        _sync_renderer_tail_pending()
        if self._loop is None or self._loop.is_closed():
            if allow_blocking_fallback:
                self.drain_blocking()
            else:
                self.discard()
            return
        if self._writer_registered:
            return
        try:
            self._loop.add_writer(self.fd, self._drain_from_loop)
            self._writer_registered = True
        except (NotImplementedError, OSError):
            if allow_blocking_fallback:
                self.drain_blocking()
            else:
                self.discard()

    def _unpark(self) -> None:
        if self._writer_registered and self._loop is not None:
            with contextlib.suppress(Exception):
                self._loop.remove_writer(self.fd)
            self._writer_registered = False
        if _fd_write_queues.get(self.fd) is self and not self.pending:
            _fd_write_queues.pop(self.fd, None)
        _sync_renderer_tail_pending()

    def discard(self) -> None:
        self.pending.clear()
        self._sync_tail_bytes = 0
        self._unpark()

    def drain_blocking(self) -> None:
        if not self.is_alive():
            self.discard()
            return
        pending = bytes(self.pending)
        self.pending.clear()
        self._sync_tail_bytes = 0
        self._unpark()
        if pending:
            with contextlib.suppress(OSError):
                _write_fd_blocking(self.fd, memoryview(pending), 0)


_fd_write_queues: dict[int, _NonblockingFdQueue] = {}
_renderer_flush_guard: RendererFlushGuard | None = None


def _sync_renderer_tail_pending() -> None:
    tty_state.set_renderer_tail_pending(any(bool(q.pending) for q in _fd_write_queues.values()))


def _check_and_prune_renderer_tails() -> bool:
    if not _fd_write_queues:
        return tty_state._renderer_tail_pending
    for queue in list(_fd_write_queues.values()):
        if not queue.is_alive():
            queue.discard()
    pending = any(bool(q.pending) for q in _fd_write_queues.values())
    tty_state.set_renderer_tail_pending(pending)
    return pending


tty_state.register_renderer_tail_checker(_check_and_prune_renderer_tails)


def _get_live_fd_queue(fd: int) -> _NonblockingFdQueue | None:
    queue = _fd_write_queues.get(fd)
    if queue is None:
        return None
    if not queue.is_alive():
        queue.discard()
        return None
    return queue


def _enqueue_fd_tail(
    fd: int,
    data: bytes,
    loop: asyncio.AbstractEventLoop | None = None,
    *,
    allow_blocking_fallback: bool = True,
) -> None:
    if not data:
        return
    queue = _get_live_fd_queue(fd)
    if queue is None:
        identity = _fd_identity(fd)
        if identity is None:
            return
        queue = _NonblockingFdQueue(fd, identity)
        _fd_write_queues[fd] = queue
    queue.enqueue(data, loop, allow_blocking_fallback=allow_blocking_fallback)


def _has_fd_tail(fd: int) -> bool:
    queue = _get_live_fd_queue(fd)
    return queue is not None and bool(queue.pending)


class RendererFlushGuard:
    """Make prompt_toolkit renderer flushes non-blocking under tty backpressure.

    ``Renderer.render`` ends with a synchronous ``output.flush()`` straight
    into fd 1; when the terminal stops draining the pty, a key-press redraw
    freezes the whole event loop. This wraps the app output's ``flush``:
    outside write cycles it drains what it can with ``O_NONBLOCK`` and
    parks the unwritten tail on a loop writer callback. Ordering is
    preserved — later flushes append to the tail — and cross-writer safety
    is handled by ``tty_state.renderer_tail_pending`` (title/notifier skip,
    write cycles await the drain).
    """

    def __init__(self, output: Any) -> None:
        self._output = output
        self._orig_flush: Callable[[], None] = output.flush

    def install(self) -> None:
        self._output.flush = self._flush

    def _take_buffered_bytes(self) -> bytes:
        buffer = getattr(self._output, "_buffer", None)
        if not isinstance(buffer, list) or not buffer:
            return b""
        data = "".join(cast("list[str]", buffer))
        buffer.clear()
        get_encoding = getattr(self._output, "encoding", None)
        encoding = "utf-8"
        if get_encoding is not None:
            with contextlib.suppress(Exception):
                encoding = str(get_encoding() or "utf-8")
        return data.encode(encoding, "replace")

    def _flush(self) -> None:
        try:
            fd = int(self._output.fileno())
            loop = asyncio.get_running_loop()
        except Exception:
            self._orig_flush()
            return
        if tty_state.scrollback_write_in_flight() and not _has_fd_tail(fd):
            # Inside a write cycle ordering relies on sequential blocking
            # writes (cycle start already ensured writability + tail drain).
            self._orig_flush()
            return
        data = self._take_buffered_bytes()
        if not data:
            return
        _enqueue_fd_tail(fd, data, loop)

    def drain_blocking(self) -> None:
        """Force any parked tail out with blocking writes (teardown/fallback)."""
        try:
            fd = int(self._output.fileno())
        except Exception:
            _sync_renderer_tail_pending()
            return
        queue = _fd_write_queues.get(fd)
        if queue is not None:
            queue.drain_blocking()


def install_renderer_flush_guard(output: Any) -> None:
    """Idempotently wrap ``output.flush`` with the non-blocking guard."""
    global _renderer_flush_guard
    if _renderer_flush_guard is not None and _renderer_flush_guard._output is output:
        return
    guard = RendererFlushGuard(output)
    guard.install()
    _renderer_flush_guard = guard


def drain_renderer_tail_blocking() -> None:
    if _renderer_flush_guard is not None:
        _renderer_flush_guard.drain_blocking()
    for queue in list(_fd_write_queues.values()):
        queue.drain_blocking()


async def _await_cpr_responses(app: Application[object], timeout: float) -> None:
    """Wait briefly for pending CPR responses, preserving renderer state.

    ``Renderer.wait_for_cpr_responses`` spawns an internal timeout task that,
    when it fires, cancels the futures it snapshotted and replaces the
    renderer's whole pending deque. Wrapping that call in ``asyncio.wait_for``
    leaks the timeout task on early cancellation, so up to a second later it
    wipes CPR futures belonging to a *later* write cycle. That desyncs
    response attribution and feeds the renderer wrong height estimates —
    visible as the bottom UI jumping while an agent streams. Wait on a
    snapshot instead and leave the deque untouched on timeout; late responses
    still resolve their futures in FIFO order.
    """
    renderer = app.renderer
    pending = renderer._waiting_for_cpr_futures
    # Safety valve: a terminal that advertises CPR support but stops
    # responding would otherwise grow the deque by one future per cycle.
    while len(pending) > 8:
        pending.popleft().cancel()
    futures = [future for future in pending if not future.done()]
    if not futures:
        return
    with contextlib.suppress(Exception):
        await asyncio.wait(futures, timeout=timeout)


@contextlib.contextmanager
def _buffer_output(output: Output) -> Generator[Callable[[], None]]:
    flush = output.flush
    output.flush = lambda: None  # ty: ignore[invalid-assignment]
    try:
        yield flush
    finally:
        output.flush = flush  # ty: ignore[invalid-assignment]


@contextlib.contextmanager
def _skip_erase_down(output: Output) -> Generator[None]:
    erase = getattr(output, "erase_down", None)
    if erase is None:
        yield
        return
    output.erase_down = lambda: None  # ty: ignore[invalid-assignment]
    try:
        yield
    finally:
        output.erase_down = erase


class _TerminalFrames:
    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.scrolling = False
        self.painted = False
        self.redraw_after_commit = False
        self.deferred_erase = ""
        self.rows_at_origin = 0


def _terminal_frames(output: Output) -> _TerminalFrames:
    frames = getattr(output, "_klaude_terminal_frames", None)
    if not isinstance(frames, _TerminalFrames):
        frames = _TerminalFrames()
        output._klaude_terminal_frames = frames  # ty: ignore[unresolved-attribute]
    return frames


async def wait_for_terminal_output(output: Output) -> None:
    async with _terminal_frames(output).lock:
        pass


def install_application_frames[T](
    app: Application[T], *, on_resize: Callable[[Size], None] | None = None
) -> Callable[[], None]:
    """Frame normal draws and allow the next app to consume an outgoing erase."""
    output = app.output
    frames = _terminal_frames(output)
    original_redraw = app._redraw
    original_invalidate = app.invalidate
    original_request_cpr = app._request_absolute_cursor_position
    original_exit = app.exit
    deferred_exit = False
    defer_erase = False
    covered_invalidation = False

    def defer_exit_erase() -> None:
        nonlocal defer_erase
        defer_erase = True

    def invalidate() -> None:
        nonlocal covered_invalidation
        covered_invalidation = False
        original_invalidate()

    def request_cpr() -> None:
        if frames.deferred_erase and frames.rows_at_origin:
            # The new layout starts at the outgoing layout's origin. Its erase
            # is still buffered, so a query would report the old editor cursor.
            app.renderer._min_available_height = min(frames.rows_at_origin, output.get_size().rows)
        elif not frames.deferred_erase:
            original_request_cpr()

    def exit_after_frame(
        result: T | None = None, exception: BaseException | type[BaseException] | None = None, style: str = ""
    ) -> None:
        nonlocal deferred_exit

        def finish() -> None:
            if exception is None:
                original_exit(result=cast("T", result), style=style)
            else:
                original_exit(exception=exception, style=style)

        pending = app._running_in_terminal_f
        if pending is None or pending.done():
            finish()
        elif not deferred_exit:
            deferred_exit = True

            async def finish_after_write() -> None:
                nonlocal deferred_exit
                try:
                    while (write := app._running_in_terminal_f) is not None and not write.done():
                        await asyncio.shield(write)
                    if app.is_running and not app.is_done:
                        finish()
                finally:
                    deferred_exit = False

            app.create_background_task(finish_after_write())

    def redraw(render_as_done: bool = False) -> None:
        nonlocal defer_erase, covered_invalidation
        if not app.is_running:
            return
        if app._running_in_terminal:
            if frames.painted:
                if covered_invalidation:
                    covered_invalidation = False
                else:
                    frames.redraw_after_commit = True
            return
        if frames.scrolling:
            original_redraw(render_as_done)
            covered_invalidation = app.invalidated
            return
        if covered_invalidation and not render_as_done:
            covered_invalidation = False
            return
        covered_invalidation = False
        # Only VT100 outputs have a buffer we can carry across app lifetimes.
        if render_as_done and defer_erase and isinstance(output, Vt100_Output):
            defer_erase = False
            frames.rows_at_origin = max(app.renderer._min_available_height, 0)
            with _buffer_output(output):
                original_redraw(render_as_done)
                frames.deferred_erase += "".join(output._buffer)
                output._buffer.clear()
            return
        if render_as_done:
            defer_erase = False
        with _buffer_output(output) as flush:
            output.write_raw(_SYNC_BEGIN)
            try:
                if frames.deferred_erase:
                    output.write_raw(frames.deferred_erase)
                    frames.deferred_erase = ""
                    with _skip_erase_down(output):
                        original_redraw(render_as_done)
                else:
                    original_redraw(render_as_done)
            finally:
                output.write_raw(_SYNC_END)
                flush()

    app._redraw = redraw  # ty: ignore[invalid-assignment]
    app.exit = exit_after_frame  # ty: ignore[invalid-assignment]
    app.invalidate = invalidate  # ty: ignore[invalid-assignment]
    app._request_absolute_cursor_position = request_cpr  # ty: ignore[invalid-assignment]
    _install_resize_boundary(app, on_resize)
    return defer_exit_erase


def _install_resize_boundary[T](app: Application[T], on_resize: Callable[[Size], None] | None) -> None:
    last_size = app.output.get_size()
    pending_size: Size | None = None
    resize_task: asyncio.Task[None] | None = None

    def resize_needed() -> bool:
        return app.renderer._last_size != pending_size

    async def apply_resize() -> None:
        nonlocal pending_size
        while pending_size is not None and app.is_running:
            await asyncio.sleep(app.min_redraw_interval or 0.02)
            async with synchronized_in_terminal(app.output, app=app, redraw_needed=resize_needed):
                # The next paint uses the latest size after the active frame.
                pending_size = None

    def record_size(size: Size) -> bool:
        nonlocal last_size
        if size == last_size:
            return False
        last_size = size
        if on_resize is not None:
            on_resize(size)
        return True

    def request_resize() -> None:
        nonlocal pending_size, resize_task
        size = app.output.get_size()
        if not record_size(size):
            return
        pending_size = size
        if app.is_running and (resize_task is None or resize_task.done()):
            resize_task = app.create_background_task(apply_resize())

    def record_starting_size(_app: Application[T]) -> None:
        record_size(app.output.get_size())

    # Record changes that happened while another app had the resize handler.
    app.on_reset += record_starting_size
    app._on_resize = request_resize  # ty: ignore[invalid-assignment]


@contextlib.asynccontextmanager
async def synchronized_in_terminal(
    output: Output | None = None,
    *,
    clear_screen: bool = False,
    app: Application[Any] | None = None,
    redraw_needed: Callable[[], bool] | None = None,
) -> AsyncGenerator[None]:
    """Buffer the erase, payload and redraw, splitting only for a CPR reply."""
    app = app or get_app_or_none()
    if output is None:
        if app is None or not app._is_running:
            await _wait_for_renderer_tail_drained()
            yield
            return
        output = app.output
    frames = _terminal_frames(output)
    previous = app._running_in_terminal_f if app is not None else None
    complete: asyncio.Future[None] = asyncio.get_running_loop().create_future()
    if app is not None:
        app._running_in_terminal_f = complete
    try:
        if previous is not None:
            await asyncio.shield(previous)
        async with frames.lock:
            await _wait_for_tty_writable()
            await _wait_for_renderer_tail_drained()
            if app is not None and not app._is_running:
                app = None
            if app is not None:
                interval = getattr(app, "min_redraw_interval", None)
                if interval:
                    delay = interval - (time.time() - app._last_redraw_time)
                    if delay > 0:
                        await asyncio.sleep(delay)
                if output.responds_to_cpr:
                    await _await_cpr_responses(app, _CPR_WAIT_TIMEOUT_S)
            if redraw_needed is not None and not redraw_needed():
                yield
                return

            tty_state.push_scrollback_cycle()
            frames.scrolling = True
            try:
                with _buffer_output(output) as flush:
                    _safe_write_raw(output, _SYNC_BEGIN)
                    if frames.deferred_erase:
                        _safe_write_raw(output, frames.deferred_erase)
                        frames.deferred_erase = ""
                    if app is not None:
                        app._running_in_terminal = True
                    cancelled = False
                    try:
                        if app is not None:
                            if clear_screen:
                                app.renderer.reset()
                            else:
                                app.renderer.erase()
                            _safe_hide_cursor(output)
                        yield
                    except asyncio.CancelledError:
                        cancelled = True
                        raise
                    finally:
                        try:
                            if not cancelled and app is not None and app._is_running:
                                app._request_absolute_cursor_position()
                                if output.responds_to_cpr and app.renderer._waiting_for_cpr_futures:
                                    await _flush_output_nonblocking(output, flush=flush)
                                    await _await_cpr_responses(app, _CPR_WAIT_TIMEOUT_S)
                                app._running_in_terminal = False
                                # The outgoing view or full screen is already clear.
                                with _skip_erase_down(output):
                                    app._redraw()
                                app._running_in_terminal = True
                                frames.painted = True
                        except asyncio.CancelledError:
                            cancelled = True
                            raise
                        finally:
                            _safe_write_raw(output, _SYNC_END)
                            if cancelled:
                                _enqueue_output_nonblocking(output, flush=flush)
                            else:
                                await _flush_output_nonblocking(output, flush=flush)
            finally:
                if app is not None:
                    app._running_in_terminal = False
                frames.scrolling = False
                frames.painted = False
                if frames.redraw_after_commit and app is not None:
                    app.invalidate()
                frames.redraw_after_commit = False
                tty_state.pop_scrollback_cycle()
    finally:
        if previous is not None and not previous.done():
            previous.add_done_callback(lambda _: complete.set_result(None))
        else:
            complete.set_result(None)


def _safe_write_raw(output: object, text: str) -> None:
    write_raw = getattr(output, "write_raw", None)
    if write_raw is None:
        return
    with contextlib.suppress(Exception):
        write_raw(text)


def _safe_hide_cursor(output: object) -> None:
    hide_cursor = getattr(output, "hide_cursor", None)
    if hide_cursor is None:
        return
    with contextlib.suppress(Exception):
        hide_cursor()


class FlickerSafeStdoutProxy(StdoutProxy):
    """``StdoutProxy`` variant that routes flushes through
    :func:`synchronized_in_terminal` instead of prompt_toolkit's stock
    ``run_in_terminal``. Tracks in-flight write futures so callers can
    enforce ordering against scrollback content (see
    :meth:`wait_for_pending_writes`).
    """

    def __init__(self, sleep_between_writes: float = 0.2, raw: bool = False) -> None:
        try:
            self._owner_loop = asyncio.get_running_loop()
        except RuntimeError:
            self._owner_loop = None
        super().__init__(sleep_between_writes=sleep_between_writes, raw=raw)
        self._pending_in_terminal: set[asyncio.Future[None]] = set()
        self._pending_lock = threading.Lock()
        self._active_write_handoffs = 0
        self._writes_suspended = 0
        self._suspended_chunks: list[str] = []
        self._writes_resumed_event: asyncio.Event | None = None

    def _get_app_loop(self) -> asyncio.AbstractEventLoop | None:
        # Keep paused writes on the same loop as the next prompt or modal.
        return self._owner_loop or super()._get_app_loop()

    def suspend_terminal_writes(self) -> None:
        """Buffer incoming scrollback writes while an external TUI owns the terminal."""
        with self._pending_lock:
            self._writes_suspended += 1
            if self._writes_resumed_event is not None:
                self._writes_resumed_event.clear()

    def resume_terminal_writes(self) -> None:
        """Flush buffered scrollback writes once the external TUI exits."""
        buffered = ""
        resumed_event: asyncio.Event | None = None
        with self._pending_lock:
            if self._writes_suspended <= 0:
                return
            self._writes_suspended -= 1
            if self._writes_suspended > 0:
                return
            if self._suspended_chunks:
                buffered = "".join(self._suspended_chunks)
                self._suspended_chunks.clear()
            resumed_event = self._writes_resumed_event
        if buffered:
            self._write_and_flush(self._get_app_loop(), buffered)
        if resumed_event is not None:
            loop = self._get_app_loop()
            if loop is not None:
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(resumed_event.set)
            else:
                resumed_event.set()

    async def wait_until_writes_resumed(self) -> None:
        """Suspend callers until external terminal ownership finishes."""
        while True:
            with self._pending_lock:
                if self._writes_suspended <= 0:
                    return
                if self._writes_resumed_event is None:
                    self._writes_resumed_event = asyncio.Event()
                event = self._writes_resumed_event
            await event.wait()

    def _write_and_flush(self, loop: asyncio.AbstractEventLoop | None, text: str) -> None:
        with self._pending_lock:
            if self._writes_suspended > 0:
                self._suspended_chunks.append(text)
                return

        def _buffer_frame(frame: str) -> None:
            self._output.enable_autowrap()
            if self.raw:
                self._output.write_raw(frame)
            else:
                self._output.write(frame)

        async def run(frame: str) -> None:
            async with synchronized_in_terminal(self._output):
                _buffer_frame(frame)

        if loop is None:
            _buffer_frame(text)
            self._output.flush()
            return

        with self._pending_lock:
            self._active_write_handoffs += 1

        def schedule() -> None:
            try:
                # One erase/write/redraw cycle per frame; cycles chain via
                # app._running_in_terminal_f, and tasks created in order run
                # their synchronous prologue in order, so frames stay FIFO.
                futures = [asyncio.ensure_future(run(frame)) for frame in _split_write_frames(text)]
                with self._pending_lock:
                    self._pending_in_terminal.update(futures)
                    self._active_write_handoffs -= 1
                for future in futures:
                    future.add_done_callback(self._discard_pending_future)
            except Exception:
                with self._pending_lock:
                    self._active_write_handoffs -= 1
                raise

        try:
            loop.call_soon_threadsafe(schedule)
        except Exception:
            with self._pending_lock:
                self._active_write_handoffs -= 1
            raise

    def _discard_pending_future(self, future: asyncio.Future[None]) -> None:
        with self._pending_lock:
            self._pending_in_terminal.discard(future)

    def _pending_snapshot(self) -> tuple[int, list[asyncio.Future[None]]]:
        with self._pending_lock:
            self._pending_in_terminal = {future for future in self._pending_in_terminal if not future.done()}
            return self._active_write_handoffs, list(self._pending_in_terminal)

    async def wait_for_pending_writes(self, *, timeout: float = 2.0) -> None:
        """Block until every queued Rich write has been dispatched and
        the resulting ``synchronized_in_terminal`` coroutines have
        completed.

        Used at sync points (e.g. before emitting a queued steering message's
        ``UserMessageEvent``) to guarantee that the previous task's
        scrollback content is fully painted before the next event lands.

        The method:

        1. Pushes the proxy's per-line buffer into the flush queue so no
           partial line lingers.
        2. Polls until the flush thread's queue is empty AND no
           in-flight ``synchronized_in_terminal`` futures remain.
        3. Awaits the in-flight futures so the caller is suspended only
           while real work is pending.

        ``timeout`` caps the wait; if reached we return early to avoid
        hanging the prompt on a misbehaving terminal.
        """
        loop = asyncio.get_event_loop()
        deadline = loop.time() + timeout
        # Force any partial-line buffer through to the flush thread.
        with contextlib.suppress(Exception):
            self.flush()
        while True:
            queue_empty = self._flush_queue.empty()
            active_handoffs, futures_pending = self._pending_snapshot()
            if queue_empty and active_handoffs == 0 and not futures_pending:
                return
            if loop.time() >= deadline:
                return
            if futures_pending:
                await asyncio.wait(futures_pending, timeout=max(0.01, deadline - loop.time()))
            # Yield so the flush thread's `call_soon_threadsafe` schedule
            # callback can land on the loop and create a new future, or
            # so a still-buffered partial line gets flushed.
            await asyncio.sleep(0.01)


async def write_scrollback_bulk(
    text: str, *, clear_screen: bool = False, before_write: Callable[[], None] | None = None
) -> None:
    """Write a large scrollback payload in a single erase/write/redraw cycle.

    ``before_write`` publishes associated layout updates after erasure, inside
    the same synchronized cycle as the text and closing redraw. A state-only
    update needs no terminal write cycle.

    Used for session-resume replay: routing the transcript through the proxy
    would split it into ``_FRAME_MAX_CHARS`` frames, and each frame's cycle
    pays CPR round trips and a bottom-UI redraw — a multi-hundred-KB replay
    then paints as dozens of visible chunks. One synchronized cycle paints
    the whole transcript at once; the non-blocking drain still protects the
    event loop against a slow terminal.
    """
    if not text and not clear_screen:
        if before_write is not None:
            before_write()
        return
    proxy = sys.stdout
    if not isinstance(proxy, FlickerSafeStdoutProxy):
        if before_write is not None:
            before_write()
        if clear_screen:
            clear = "\x1b[2J\x1b[3J\x1b[H" + text
            text = _SYNC_BEGIN + clear + _SYNC_END if sys.stdout.isatty() else clear
        sys.stdout.write(text)
        with contextlib.suppress(Exception):
            sys.stdout.flush()
        return
    # Writes already queued through the proxy (welcome banner, notices)
    # must land before the transcript.
    await proxy.wait_until_writes_resumed()
    await proxy.wait_for_pending_writes()
    output = proxy._output
    async with synchronized_in_terminal(output, clear_screen=clear_screen):
        if before_write is not None:
            before_write()
        output.enable_autowrap()
        if clear_screen:
            output.write_raw("\x1b[2J\x1b[3J\x1b[H")
        output.write_raw(text)


@contextlib.asynccontextmanager
async def suspend_flicker_safe_stdout(*, settle_timeout: float = 2.0) -> AsyncIterator[None]:
    """Wait for pending writes, buffer new scrollback writes while yielded, then flush."""
    proxy = sys.stdout
    if not isinstance(proxy, FlickerSafeStdoutProxy):
        yield
        return
    await proxy.wait_for_pending_writes(timeout=settle_timeout)
    proxy.suspend_terminal_writes()
    try:
        yield
    finally:
        proxy.resume_terminal_writes()


async def settle_flicker_safe_stdout(*, timeout: float = 2.0) -> None:
    """If the active ``sys.stdout`` is a :class:`FlickerSafeStdoutProxy`,
    wait for all queued Rich writes to be dispatched and the resulting
    in_terminal cycles to finish.

    Safe to call from anywhere; no-op when stdout has not been patched
    or when the active proxy is a different type.
    """
    proxy = sys.stdout
    if isinstance(proxy, FlickerSafeStdoutProxy):
        await proxy.wait_for_pending_writes(timeout=timeout)


@contextlib.contextmanager
def flicker_safe_patch_stdout(
    *,
    raw: bool = True,
    sleep_between_writes: float = 0.5,
) -> Generator[None]:
    """Drop-in replacement for ``prompt_toolkit.patch_stdout.patch_stdout``.

    Defaults differ from prompt_toolkit:

    * ``raw=True`` — Rich emits ANSI directly; we never want it stripped.
    * ``sleep_between_writes=0.5`` — bump from prompt_toolkit's 0.2s to halve
      the cycle frequency during streaming. Stable scrollback text appears
      in slightly larger chunks (every ~0.5s) but with materially less
      flicker.
    """
    proxy = FlickerSafeStdoutProxy(sleep_between_writes=sleep_between_writes, raw=raw)
    original_stdout = sys.stdout
    original_stderr = sys.stderr
    sys.stdout = cast(TextIO, proxy)
    sys.stderr = cast(TextIO, proxy)
    try:
        yield
    finally:
        sys.stdout = original_stdout
        sys.stderr = original_stderr
        proxy.close()
