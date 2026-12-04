# pyright: reportPrivateUsage=false

import asyncio
import fcntl
import os
import time
from types import SimpleNamespace

import pytest


def test_synchronized_in_terminal_no_app_yields_cleanly() -> None:
    """When no prompt-toolkit Application is running we must transparently
    no-op so non-interactive paths (replay, headless tests) keep working."""
    from klaude_code.tui.input.flicker_safe_stdout import synchronized_in_terminal

    entered = False

    async def _run() -> None:
        nonlocal entered
        async with synchronized_in_terminal():
            entered = True

    asyncio.run(_run())
    assert entered is True


def test_flicker_safe_proxy_constructs_with_raw_default() -> None:
    """Sanity: defaults are raw=True (Rich ANSI passes through) and the
    bumped throttle is honored."""
    from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy

    proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.5, raw=True)
    try:
        assert proxy.raw is True
        assert proxy.sleep_between_writes == 0.5
    finally:
        proxy.close()


def test_synchronized_in_terminal_times_out_stale_cpr(monkeypatch) -> None:
    """A stale CPR wait must not block the first scrollback write after submit.

    On timeout the pending CPR futures must be left intact (not cancelled,
    not cleared) so a late response is still attributed FIFO to the request
    that triggered it.
    """

    from collections import deque

    import klaude_code.tui.input.flicker_safe_stdout as module

    class _FakeRenderer:
        def __init__(self) -> None:
            self._waiting_for_cpr_futures: deque[asyncio.Future[None]] = deque()

        def erase(self) -> None:
            return None

        def reset(self) -> None:
            return None

    class _FakeOutput:
        responds_to_cpr = True

        def write_raw(self, _text: str) -> None:
            return None

        def flush(self) -> None:
            return None

    renderer = _FakeRenderer()
    app = SimpleNamespace(
        _is_running=True,
        _running_in_terminal_f=None,
        _running_in_terminal=False,
        output=_FakeOutput(),
        renderer=renderer,
        _request_absolute_cursor_position=lambda: None,
        _redraw=lambda: None,
    )
    monkeypatch.setattr(module, "get_app_or_none", lambda: app)
    monkeypatch.setattr(module, "_CPR_WAIT_TIMEOUT_S", 0.01)

    entered = False

    async def _run() -> None:
        nonlocal entered
        stale: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        renderer._waiting_for_cpr_futures.append(stale)
        async with module.synchronized_in_terminal():
            entered = True
        assert not stale.cancelled()
        assert renderer._waiting_for_cpr_futures

    asyncio.run(asyncio.wait_for(_run(), timeout=0.2))
    assert entered is True


def test_flicker_safe_patch_stdout_swaps_streams() -> None:
    """Using the context manager replaces sys.stdout/stderr while active and
    restores them on exit."""
    import sys

    from klaude_code.tui.input.flicker_safe_stdout import (
        FlickerSafeStdoutProxy,
        flicker_safe_patch_stdout,
    )

    original_stdout = sys.stdout
    original_stderr = sys.stderr
    with flicker_safe_patch_stdout():
        assert isinstance(sys.stdout, FlickerSafeStdoutProxy)
        assert sys.stderr is sys.stdout
    assert sys.stdout is original_stdout
    assert sys.stderr is original_stderr


def test_settle_flicker_safe_stdout_returns_when_no_pending_work() -> None:
    """When there are no buffered writes, settle returns promptly. This is
    the common case at the runner sync points and must not hang."""
    from klaude_code.tui.input.flicker_safe_stdout import (
        FlickerSafeStdoutProxy,
        settle_flicker_safe_stdout,
    )

    proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.5, raw=True)

    async def _scenario() -> None:
        # Without a patched sys.stdout, settle is a no-op.
        await settle_flicker_safe_stdout()

        # Even with the proxy installed, an empty queue + no in-flight
        # futures returns straight away.
        try:
            import sys

            original = sys.stdout
            sys.stdout = proxy  # type: ignore[assignment]
            try:
                await settle_flicker_safe_stdout(timeout=0.5)
            finally:
                sys.stdout = original
        finally:
            proxy.close()

    asyncio.run(_scenario())


def test_wait_for_pending_writes_drains_in_flight_futures() -> None:
    """When in-flight in_terminal futures exist, wait_for_pending_writes
    awaits them. We simulate this by putting a completed future into the
    pending set; the wait should resolve."""
    from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy

    proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.5, raw=True)

    async def _scenario() -> None:
        loop = asyncio.get_event_loop()
        future: asyncio.Future[None] = loop.create_future()
        with proxy._pending_lock:
            proxy._pending_in_terminal.add(future)

        async def _resolve_after_yield() -> None:
            await asyncio.sleep(0)
            if not future.done():
                future.set_result(None)

        resolve_task = loop.create_task(_resolve_after_yield())
        await proxy.wait_for_pending_writes(timeout=1.0)
        await resolve_task
        assert future.done()

    try:
        asyncio.run(_scenario())
    finally:
        proxy.close()


def test_wait_for_pending_writes_timeout_does_not_cancel_in_flight_future() -> None:
    """Timeout stops waiting but leaves the real terminal write task alive."""
    from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy

    proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.5, raw=True)

    async def _scenario() -> None:
        loop = asyncio.get_event_loop()
        future: asyncio.Future[None] = loop.create_future()
        with proxy._pending_lock:
            proxy._pending_in_terminal.add(future)

        await proxy.wait_for_pending_writes(timeout=0.01)

        assert not future.done()
        assert not future.cancelled()
        future.set_result(None)

    try:
        asyncio.run(_scenario())
    finally:
        proxy.close()


def test_split_write_frames_small_text_single_frame() -> None:
    """The common streaming case (small flush) must stay a single cycle."""
    from klaude_code.tui.input.flicker_safe_stdout import _split_write_frames

    text = "line one\nline two\n"
    assert _split_write_frames(text, max_chars=100) == [text]


def test_split_write_frames_breaks_on_line_boundaries() -> None:
    """Large payloads split into line-aligned frames that rejoin losslessly:
    the redraw between cycles paints the bottom UI at the cursor row, so no
    frame may end mid-line."""
    from klaude_code.tui.input.flicker_safe_stdout import _split_write_frames

    lines = [f"line {i:04d} with some padding text\n" for i in range(100)]
    text = "".join(lines)
    frames = _split_write_frames(text, max_chars=200)

    assert len(frames) > 1
    assert "".join(frames) == text
    for frame in frames[:-1]:
        assert frame.endswith("\n")
        assert len(frame) <= 200


def test_split_write_frames_keeps_oversized_line_whole() -> None:
    """A single line longer than the cap must not split mid-line (and thus
    mid-escape-sequence at a frame boundary)."""
    from klaude_code.tui.input.flicker_safe_stdout import _split_write_frames

    huge = "x" * 500
    text = f"short\n{huge}\nshort\n"
    frames = _split_write_frames(text, max_chars=100)

    assert "".join(frames) == text
    assert any(huge in frame for frame in frames)


def test_write_fd_nonblocking_keeps_loop_alive_under_backpressure() -> None:
    """Writing a payload much larger than the pipe buffer against a slow
    reader must not block the event loop: a concurrent ticker task has to
    keep running while the drain is in progress, and every byte must arrive
    intact. This is the regression test for the mid-write loop freeze
    (queue box disappearing / frozen spinner during large tool results)."""
    import klaude_code.tui.input.flicker_safe_stdout as module

    read_fd, write_fd = os.pipe()
    payload = bytes(range(256)) * 4096  # 1 MiB, far beyond the pipe buffer
    received = bytearray()
    ticks = 0

    async def _scenario() -> None:
        nonlocal ticks
        loop = asyncio.get_running_loop()

        async def _ticker() -> None:
            nonlocal ticks
            while True:
                ticks += 1
                await asyncio.sleep(0.005)

        def _slow_drain() -> None:
            while len(received) < len(payload):
                time.sleep(0.002)
                received.extend(os.read(read_fd, 65536))

        ticker = asyncio.create_task(_ticker())
        drain = loop.run_in_executor(None, _slow_drain)
        try:
            await module._write_fd_nonblocking(write_fd, payload)
            await drain
        finally:
            ticker.cancel()

    try:
        asyncio.run(asyncio.wait_for(_scenario(), timeout=10.0))
        assert bytes(received) == payload
        # A blocking write would freeze the loop for the whole drain
        # (ticks stays 0-1); the non-blocking path keeps it running.
        assert ticks >= 3
        # The fd must be left blocking (macOS F_GETFL reports extra
        # kernel-internal bits, so compare the O_NONBLOCK bit only).
        assert not (fcntl.fcntl(write_fd, fcntl.F_GETFL) & os.O_NONBLOCK)
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_flush_output_nonblocking_writes_buffer_through_fd() -> None:
    """With a Vt100-shaped output the buffer is drained via the fd and
    cleared, exactly like the stock flush but loop-friendly."""
    import klaude_code.tui.input.flicker_safe_stdout as module

    read_fd, write_fd = os.pipe()

    class _Vt100Like:
        def __init__(self) -> None:
            self._buffer: list[str] = ["hello ", "world\n"]

        def fileno(self) -> int:
            return write_fd

        def encoding(self) -> str:
            return "utf-8"

        def flush(self) -> None:
            raise AssertionError("blocking flush must not be used on the fd path")

    output = _Vt100Like()
    try:
        asyncio.run(module._flush_output_nonblocking(output))
        assert output._buffer == []
        assert os.read(read_fd, 1024) == b"hello world\n"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_flush_output_nonblocking_falls_back_without_fd() -> None:
    """Outputs without Vt100 internals (plain-text outputs in tests) must
    fall back to the stock blocking flush with the buffer intact."""
    import klaude_code.tui.input.flicker_safe_stdout as module

    flushed = False

    class _PlainOutput:
        def __init__(self) -> None:
            self._buffer: list[str] = ["content"]

        def fileno(self) -> int:
            raise OSError("no fd")

        def encoding(self) -> str:
            return "utf-8"

        def flush(self) -> None:
            nonlocal flushed
            flushed = True

    output = _PlainOutput()
    asyncio.run(module._flush_output_nonblocking(output))
    assert flushed is True
    assert output._buffer == ["content"]


def test_wait_for_pending_writes_waits_for_thread_handoff() -> None:
    """A flush item can be off the queue before its future is registered;
    settle must still wait for that handoff to finish."""
    from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy

    proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.5, raw=True)

    async def _scenario() -> None:
        loop = asyncio.get_event_loop()
        with proxy._pending_lock:
            proxy._active_write_handoffs += 1

        async def _finish_handoff() -> None:
            await asyncio.sleep(0.02)
            with proxy._pending_lock:
                proxy._active_write_handoffs -= 1

        start = loop.time()
        handoff_task = loop.create_task(_finish_handoff())
        await proxy.wait_for_pending_writes(timeout=1.0)
        await handoff_task

        assert loop.time() - start >= 0.02

    try:
        asyncio.run(_scenario())
    finally:
        proxy.close()


def test_renderer_flush_guard_parks_tail_and_drains_when_writable() -> None:
    """A renderer flush into a full pipe must return immediately (loop stays
    alive), park the unwritten tail, mark it via tty_state, and finish the
    write once the reader drains — with byte order preserved."""
    import klaude_code.tui.input.flicker_safe_stdout as module
    from klaude_code.tui.terminal import tty_state

    read_fd, write_fd = os.pipe()
    # Fill the pipe so the first non-blocking write cannot complete.
    os.set_blocking(write_fd, False)
    preload = 0
    try:
        while True:
            preload += os.write(write_fd, b"x" * 4096)
    except BlockingIOError:
        pass
    os.set_blocking(write_fd, True)

    frame = "F" * 8192

    class _Vt100Like:
        def __init__(self) -> None:
            self._buffer: list[str] = [frame]

        def fileno(self) -> int:
            return write_fd

        def encoding(self) -> str:
            return "utf-8"

        def flush(self) -> None:
            raise AssertionError("guard must not fall back to the blocking flush here")

    output = _Vt100Like()
    received = bytearray()

    async def _scenario() -> None:
        loop = asyncio.get_running_loop()
        guard = module.RendererFlushGuard(output)
        guard.install()
        started = loop.time()
        output.flush()
        # The flush returned without blocking on the full pipe.
        assert loop.time() - started < 1.0
        assert tty_state.renderer_tail_pending()
        assert output._buffer == []

        def _drain_all() -> None:
            target = preload + len(frame)
            while len(received) < target:
                time.sleep(0.001)
                received.extend(os.read(read_fd, 65536))

        await loop.run_in_executor(None, _drain_all)
        # Give the loop writer callback a few iterations to finish the tail.
        for _ in range(100):
            if not tty_state.renderer_tail_pending():
                break
            await asyncio.sleep(0.01)
        assert not tty_state.renderer_tail_pending()

    try:
        asyncio.run(asyncio.wait_for(_scenario(), timeout=10.0))
        assert bytes(received[preload:]) == frame.encode()
    finally:
        tty_state.set_renderer_tail_pending(False)
        os.close(read_fd)
        os.close(write_fd)


def test_renderer_flush_guard_writes_through_when_unobstructed() -> None:
    """With room in the pipe the guard behaves like the stock flush: bytes
    land immediately and no tail is parked."""
    import klaude_code.tui.input.flicker_safe_stdout as module
    from klaude_code.tui.terminal import tty_state

    read_fd, write_fd = os.pipe()

    class _Vt100Like:
        def __init__(self) -> None:
            self._buffer: list[str] = ["prompt line\n"]

        def fileno(self) -> int:
            return write_fd

        def encoding(self) -> str:
            return "utf-8"

        def flush(self) -> None:
            raise AssertionError("unexpected blocking flush")

    output = _Vt100Like()

    async def _scenario() -> None:
        guard = module.RendererFlushGuard(output)
        guard.install()
        output.flush()
        assert not tty_state.renderer_tail_pending()

    try:
        asyncio.run(_scenario())
        assert os.read(read_fd, 1024) == b"prompt line\n"
    finally:
        os.close(read_fd)
        os.close(write_fd)


def test_scrollback_cycle_flag_blocks_raw_writers() -> None:
    """scrollback_write_in_flight() must cover the whole cycle window and
    the renderer-tail window so title/notifier raw writes stay out."""
    from klaude_code.tui.terminal import tty_state

    assert not tty_state.scrollback_write_in_flight()
    tty_state.push_scrollback_cycle()
    try:
        assert tty_state.scrollback_write_in_flight()
    finally:
        tty_state.pop_scrollback_cycle()
    assert not tty_state.scrollback_write_in_flight()

    tty_state.set_renderer_tail_pending(True)
    try:
        assert tty_state.scrollback_write_in_flight()
    finally:
        tty_state.set_renderer_tail_pending(False)
    assert not tty_state.scrollback_write_in_flight()


def test_write_scrollback_bulk_without_proxy_writes_directly() -> None:
    """When sys.stdout is not the flicker-safe proxy (headless, tests),
    the bulk payload must still reach stdout verbatim."""
    import io
    import sys

    from klaude_code.tui.input.flicker_safe_stdout import write_scrollback_bulk

    buffer = io.StringIO()
    original = sys.stdout
    sys.stdout = buffer
    try:
        asyncio.run(write_scrollback_bulk("line1\nline2\n"))
    finally:
        sys.stdout = original
    assert buffer.getvalue() == "line1\nline2\n"


def test_write_scrollback_bulk_can_clear_before_replay() -> None:
    import io
    import sys

    from klaude_code.tui.input.flicker_safe_stdout import write_scrollback_bulk

    buffer = io.StringIO()
    original = sys.stdout
    sys.stdout = buffer
    try:
        asyncio.run(write_scrollback_bulk("transcript\n", clear_screen=True))
    finally:
        sys.stdout = original
    assert buffer.getvalue() == "\x1b[2J\x1b[3J\x1b[Htranscript\n"


def test_write_scrollback_bulk_lands_after_queued_proxy_writes() -> None:
    """The bulk payload must not overtake writes already queued through the
    proxy's flush thread — the replay transcript has to land after the
    welcome banner."""
    import sys

    from klaude_code.tui.input.flicker_safe_stdout import (
        FlickerSafeStdoutProxy,
        write_scrollback_bulk,
    )

    proxy = FlickerSafeStdoutProxy(sleep_between_writes=0.01, raw=True)
    written: list[str] = []
    proxy._output = SimpleNamespace(  # ty: ignore[invalid-assignment] # type: ignore[assignment]
        enable_autowrap=lambda: None,
        write_raw=written.append,
        write=written.append,
        flush=lambda: None,
    )

    async def _scenario() -> None:
        proxy.write("queued\n")
        await write_scrollback_bulk("bulk-payload\n")

    original = sys.stdout
    sys.stdout = proxy  # type: ignore[assignment]
    try:
        asyncio.run(_scenario())
    finally:
        sys.stdout = original
        proxy.close()

    joined = "".join(written)
    assert joined.index("queued") < joined.index("bulk-payload")


def test_bulk_render_capture_buffers_output_and_restores_console() -> None:
    """bulk_render_capture must route console output (with ANSI styling)
    into the buffer and fully restore console file/size afterwards."""
    from rich.text import Text

    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer(theme="dark")
    console = renderer.console
    old_file = console._file
    old_width, old_height = console._width, console._height

    with renderer.bulk_render_capture() as buffer:
        assert console.is_terminal
        renderer.print(Text("styled", style="bold red"))
        captured_width = console.size.width

    assert "styled" in buffer.getvalue()
    assert console._file is old_file
    assert console._width == old_width
    assert console._height == old_height
    assert captured_width > 0


def test_interactive_command_frame_defers_layout_until_terminal_commit(monkeypatch) -> None:
    import klaude_code.tui.renderer as module
    from klaude_code.protocol import events
    from klaude_code.tui.commands import MainTaskStatus, RenderNotice
    from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy

    order: list[str] = []
    proxy = FlickerSafeStdoutProxy(raw=True)
    renderer = module.TUICommandRenderer(status_sink=lambda *_: order.append("status"))
    from typing import TextIO, cast

    renderer.console.file = cast(TextIO, proxy)

    async def commit(text: str, *, before_write=None) -> None:
        # No bottom-state mutation may escape while the text is still queued.
        assert order == []
        assert "tool finished" in text
        order.append("erase")
        assert before_write is not None
        before_write()
        order.extend(["write", "redraw"])

    monkeypatch.setattr(module, "write_scrollback_bulk", commit)
    try:
        asyncio.run(
            renderer.execute(
                [
                    MainTaskStatus("Working"),
                    RenderNotice(events.NoticeEvent(session_id="main", content="tool finished")),
                ]
            )
        )
    finally:
        proxy.close()
    assert order == ["erase", "status", "write", "redraw"]


def test_captured_markdown_does_not_close_outer_synchronized_frame() -> None:
    from klaude_code.tui.commands import AppendAssistant, EndAssistantStream, StartAssistantStream
    from klaude_code.tui.renderer import TUICommandRenderer

    renderer = TUICommandRenderer()
    with renderer.bulk_render_capture() as buffer:
        asyncio.run(
            renderer.execute(
                [
                    StartAssistantStream("main"),
                    AppendAssistant("main", "The answer."),
                    EndAssistantStream("main"),
                ]
            )
        )
    assert "The answer." in buffer.getvalue()
    assert "\x1b[?2026" not in buffer.getvalue()


def test_resize_during_partial_ansi_write_waits_for_frame(monkeypatch) -> None:
    import io

    from prompt_toolkit.application.current import create_app_session, set_app
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.input import create_pipe_input
    from prompt_toolkit.output.vt100 import Vt100_Output

    import klaude_code.tui.input.flicker_safe_stdout as module
    from klaude_code.tui.input.prompt_toolkit import PromptToolkitInput

    async def scenario() -> None:
        size = Size(rows=24, columns=80)
        stream = io.StringIO()
        output = Vt100_Output(stream, lambda: size, term="xterm", enable_cpr=False)
        monkeypatch.setattr(output, "fileno", lambda: 1)
        monkeypatch.setattr("klaude_code.tui.input.prompt_toolkit.install_renderer_flush_guard", lambda _: None)

        with create_pipe_input() as pipe, create_app_session(input=pipe, output=output):
            rebuilds: list[int] = []
            prompt = PromptToolkitInput(request_refresh_transcript=lambda: rebuilds.append(size.columns))
            app = prompt._session.app
            ready = asyncio.Event()
            resized = asyncio.Event()
            app.after_render += lambda _: ready.set()
            app.after_render += lambda _: resized.set() if app.renderer._last_size == size and size.rows == 32 else None
            task = asyncio.create_task(app.run_async())
            await asyncio.wait_for(ready.wait(), 1)
            stream.seek(0)
            stream.truncate()
            writes: list[bytes] = []

            async def partial_write(_fd: int, payload: bytes) -> None:
                nonlocal size
                writes.append(payload)
                marker = payload.find(b"\x1b[31mcolor")
                if marker == -1:
                    stream.write(payload.decode())
                    return
                split = marker + 2
                stream.write(payload[:split].decode())
                visible_bytes = stream.getvalue()
                for rows in range(25, 33):
                    size = Size(rows=rows, columns=80)
                    app._on_resize()
                    app._on_resize()
                # Let the resize task reach the terminal boundary.
                await asyncio.sleep(0.06)
                assert stream.getvalue() == visible_bytes
                stream.write(payload[split:].decode())

            monkeypatch.setattr(module, "_write_fd_nonblocking", partial_write)
            try:
                with set_app(app):
                    async with module.synchronized_in_terminal():
                        output.write_raw("\x1b[31mcolor\x1b[0m\n")
                        app.invalidate()
                await asyncio.wait_for(resized.wait(), 1)
                await asyncio.sleep(0.32)
                result = stream.getvalue()
                assert "\x1b[31mcolor\x1b[0m" in result
                assert result.count("\x1b[J") == 2
                assert result.count("\x1b[?2026h") == result.count("\x1b[?2026l") == 2
                assert len(writes) == 2
                assert rebuilds == []
            finally:
                app.exit()
                await task

    asyncio.run(scenario())


def test_paused_prompt_rebuild_emits_one_synchronized_clear(monkeypatch) -> None:
    import io
    import sys

    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    from klaude_code.tui.input.flicker_safe_stdout import FlickerSafeStdoutProxy, write_scrollback_bulk

    stream = io.StringIO()
    output = Vt100_Output(stream, lambda: Size(rows=24, columns=80), term="xterm", enable_cpr=False)
    with FlickerSafeStdoutProxy(raw=True) as proxy:
        proxy._output = output
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", proxy)
            asyncio.run(write_scrollback_bulk("rebuilt\n", clear_screen=True))
    assert stream.getvalue() == "\x1b[?2026h\x1b[?7h\x1b[2J\x1b[3J\x1b[Hrebuilt\n\x1b[?2026l"


def test_cancelled_write_queues_tail_without_blocking_loop() -> None:
    """Cancelling a blocked terminal write must hand remaining bytes and _SYNC_END
    to the non-blocking fd queue instead of blocking the event loop."""
    from prompt_toolkit.data_structures import Size
    from prompt_toolkit.output.vt100 import Vt100_Output

    from klaude_code.tui.input import flicker_safe_stdout as module
    from klaude_code.tui.terminal import tty_state

    async def _run() -> None:
        read_fd, write_fd = os.pipe()
        received = bytearray()
        try:
            # Fill pipe until O_NONBLOCK writes stop accepting bytes.
            flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
            fcntl.fcntl(write_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            filler_len = 0
            try:
                while True:
                    filler_len += os.write(write_fd, b"X" * 4096)
            except BlockingIOError:
                pass
            finally:
                fcntl.fcntl(write_fd, fcntl.F_SETFL, flags)

            writer_file = os.fdopen(write_fd, "w", buffering=1, closefd=False)
            output = Vt100_Output(writer_file, lambda: Size(rows=24, columns=80), term="xterm", enable_cpr=False)
            body = "A" * 16384 + "END_MARKER"

            async def _write_frame() -> None:
                async with module.synchronized_in_terminal(output):
                    output.write_raw(body)

            task = asyncio.create_task(_write_frame())
            await asyncio.sleep(0.02)
            assert not task.done()

            # Cancel while the pipe is still full; the event loop must stay free.
            t0 = asyncio.get_running_loop().time()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            cancel_elapsed = asyncio.get_running_loop().time() - t0
            assert cancel_elapsed < 0.1
            assert tty_state.renderer_tail_pending()

            # A short timer fires immediately while the reader is still stalled.
            t1 = asyncio.get_running_loop().time()
            await asyncio.sleep(0.01)
            assert asyncio.get_running_loop().time() - t1 < 0.1

            # Drain the pipe asynchronously and confirm all bytes + _SYNC_END arrive in order.
            expected = ("\x1b[?2026h" + body + "\x1b[?2026l").encode("utf-8")
            total_expected = filler_len + len(expected)
            rflags = fcntl.fcntl(read_fd, fcntl.F_GETFL)
            fcntl.fcntl(read_fd, fcntl.F_SETFL, rflags | os.O_NONBLOCK)
            deadline = asyncio.get_running_loop().time() + 2.0
            while len(received) < total_expected and asyncio.get_running_loop().time() < deadline:
                try:
                    chunk = os.read(read_fd, 65536)
                    if chunk:
                        received.extend(chunk)
                except BlockingIOError:
                    await asyncio.sleep(0.005)
            assert bytes(received[filler_len:]) == expected
            await asyncio.sleep(0.01)
            assert not tty_state.renderer_tail_pending()
            writer_file.close()
        finally:
            module.drain_renderer_tail_blocking()
            tty_state.set_renderer_tail_pending(False)
            os.close(read_fd)
            os.close(write_fd)

    asyncio.run(_run())


def test_cancelled_oversized_frame_does_not_block_loop() -> None:
    """Cancelling a >1 MiB write on a full pipe must stay non-blocking."""
    from klaude_code.tui.input import flicker_safe_stdout as module
    from klaude_code.tui.terminal import tty_state

    async def _run() -> None:
        read_fd, write_fd = os.pipe()
        try:
            flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
            fcntl.fcntl(write_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            try:
                while True:
                    os.write(write_fd, b"X" * 4096)
            except BlockingIOError:
                pass
            finally:
                fcntl.fcntl(write_fd, fcntl.F_SETFL, flags)

            oversized = b"B" * (module._RENDERER_TAIL_MAX_BYTES + 131072)
            task = asyncio.create_task(module._write_fd_nonblocking(write_fd, oversized))
            await asyncio.sleep(0.02)
            assert not task.done()

            t0 = asyncio.get_running_loop().time()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert asyncio.get_running_loop().time() - t0 < 0.1
            assert tty_state.renderer_tail_pending()

            # Subsequent synchronous renderer flush onto the >1 MiB async tail must also stay non-blocking.
            t_flush = asyncio.get_running_loop().time()
            module._enqueue_fd_tail(write_fd, b"NEXT_REDRAW", asyncio.get_running_loop())
            assert asyncio.get_running_loop().time() - t_flush < 0.1

            t1 = asyncio.get_running_loop().time()
            await asyncio.sleep(0.01)
            assert asyncio.get_running_loop().time() - t1 < 0.1
        finally:
            os.close(read_fd)
            os.close(write_fd)
            assert not tty_state.renderer_tail_pending()

    asyncio.run(_run())


def test_cancelled_write_does_not_leak_to_reused_fd_during_await() -> None:
    """If the fd is closed and reused while awaiting writability, cancellation must not write stale bytes to the new fd."""
    from klaude_code.tui.input import flicker_safe_stdout as module
    from klaude_code.tui.terminal import tty_state

    async def _run() -> None:
        read_fd, write_fd = os.pipe()
        read_fd2: int | None = None
        write_fd2: int | None = None
        try:
            flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
            fcntl.fcntl(write_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            try:
                while True:
                    os.write(write_fd, b"X" * 4096)
            except BlockingIOError:
                pass
            finally:
                fcntl.fcntl(write_fd, fcntl.F_SETFL, flags)

            task = asyncio.create_task(module._write_fd_nonblocking(write_fd, b"STALE_FRAME" * 4096))
            await asyncio.sleep(0.02)
            assert not task.done()

            # Close old pipe and open a new pipe (reusing write_fd) while the write is suspended.
            os.close(write_fd)
            os.close(read_fd)
            read_fd2, write_fd2 = os.pipe()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.sleep(0.02)

            # New pipe must receive zero bytes from the cancelled old frame.
            rflags = fcntl.fcntl(read_fd2, fcntl.F_GETFL)
            fcntl.fcntl(read_fd2, fcntl.F_SETFL, rflags | os.O_NONBLOCK)
            with pytest.raises(BlockingIOError):
                os.read(read_fd2, 4096)
            assert not tty_state.renderer_tail_pending()
        finally:
            if read_fd2 is not None:
                os.close(read_fd2)
            if write_fd2 is not None:
                os.close(write_fd2)
            tty_state.set_renderer_tail_pending(False)

    asyncio.run(_run())


def test_closed_and_reused_fd_discards_stale_tail() -> None:
    """Closing a fd with parked tail bytes must clear pending state and never leak bytes to a reused fd."""
    from klaude_code.tui.input import flicker_safe_stdout as module
    from klaude_code.tui.terminal import tty_state

    async def _run() -> None:
        read_fd, write_fd = os.pipe()
        read_fd2: int | None = None
        write_fd2: int | None = None
        try:
            flags = fcntl.fcntl(write_fd, fcntl.F_GETFL)
            fcntl.fcntl(write_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
            try:
                while True:
                    os.write(write_fd, b"X" * 4096)
            except BlockingIOError:
                pass
            finally:
                fcntl.fcntl(write_fd, fcntl.F_SETFL, flags)

            module._enqueue_fd_tail(write_fd, b"STALE_OLD_TAIL", asyncio.get_running_loop())
            assert tty_state.renderer_tail_pending()

            # Close old pipe; pending state clears immediately and writer is unregistered.
            os.close(write_fd)
            os.close(read_fd)
            assert not tty_state.renderer_tail_pending()

            # Reopen a new pipe (typically reusing the same fd number) and write fresh data.
            read_fd2, write_fd2 = os.pipe()
            module._enqueue_fd_tail(write_fd2, b"FRESH_DATA", asyncio.get_running_loop())
            await asyncio.sleep(0.02)
            data = os.read(read_fd2, 4096)
            assert data == b"FRESH_DATA"
            assert not tty_state.renderer_tail_pending()
        finally:
            if read_fd2 is not None:
                os.close(read_fd2)
            if write_fd2 is not None:
                os.close(write_fd2)
            tty_state.set_renderer_tail_pending(False)

    asyncio.run(_run())
