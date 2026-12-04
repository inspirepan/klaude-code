"""Translate terminal/process termination into awaited Runtime cleanup."""

import asyncio
import contextlib
import signal
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import FrameType


@dataclass
class TerminationState:
    signal_name: str | None = None

    @property
    def terminated_by_signal(self) -> bool:
        return self.signal_name is not None


@contextlib.contextmanager
def cancel_on_termination(*, on_terminate: Callable[[], None] | None = None) -> Iterator[TerminationState]:
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    state = TerminationState()
    previous = {}
    if task is not None:

        def cancel(signum: int, _frame: FrameType | None) -> None:
            state.signal_name = signal.Signals(signum).name
            if on_terminate is not None:
                with contextlib.suppress(Exception):
                    on_terminate()
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(task.cancel)

        for signum in (signal.SIGTERM, signal.SIGHUP):
            try:
                handler = signal.signal(signum, cancel)
            except (NotImplementedError, RuntimeError, ValueError):
                continue
            previous[signum] = handler
    try:
        yield state
    finally:
        for signum, handler in previous.items():
            with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
                signal.signal(signum, handler)
