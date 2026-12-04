import asyncio
import signal

import pytest

from klaude_code.app.process_lifecycle import cancel_on_termination


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM])
def test_on_terminate_runs_before_cancellation_even_if_it_raises(signum: signal.Signals) -> None:
    async def run() -> None:
        task = asyncio.current_task()
        assert task is not None
        seen: list[tuple[str | None, int]] = []

        def on_terminate() -> None:
            seen.append((state.signal_name, task.cancelling()))
            raise RuntimeError("callback failed")

        with cancel_on_termination(on_terminate=on_terminate) as state:
            signal.raise_signal(signum)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(1)
            assert seen == [(signum.name, 0)]

    asyncio.run(run())


@pytest.mark.parametrize("signum", [signal.SIGHUP, signal.SIGTERM])
def test_cancel_on_termination_records_signal_and_restores_handlers(signum: signal.Signals) -> None:
    seen: list[int] = []

    def previous_handler(received: int, _frame: object) -> None:
        seen.append(received)

    async def run() -> None:
        with cancel_on_termination() as state:
            assert not state.terminated_by_signal
            assert state.signal_name is None
            signal.raise_signal(signum)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.sleep(1)
            assert state.terminated_by_signal
            assert state.signal_name == signum.name

        assert signal.getsignal(signal.SIGHUP) is previous_handler
        assert signal.getsignal(signal.SIGTERM) is previous_handler
        signal.raise_signal(signum)
        assert seen == [signum]

    previous_hup = signal.signal(signal.SIGHUP, previous_handler)
    previous_term = signal.signal(signal.SIGTERM, previous_handler)
    try:
        asyncio.run(run())
    finally:
        signal.signal(signal.SIGHUP, previous_hup)
        signal.signal(signal.SIGTERM, previous_term)
