"""Run terminal modals and hand stdin back to the prompt after they close."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextvars import ContextVar
from threading import Event

from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app_session

from klaude_code.tui.input.flicker_safe_stdout import install_application_frames, wait_for_terminal_output

_prompt_loop: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar("modal_prompt_loop", default=None)


def create_modal_application[T](factory: Callable[[], Application[T]]) -> Application[T]:
    prompt_loop = _prompt_loop.get()
    if prompt_loop is None:
        return factory()

    async def create() -> Application[T]:
        # Renderer construction flushes cursor controls to the shared output.
        await wait_for_terminal_output(get_app_session().output)
        return factory()

    return asyncio.run_coroutine_threadsafe(create(), prompt_loop).result()


def run_modal[T](app: Application[T], closed: Event | None = None) -> T | None:
    if closed is not None and closed.is_set():
        return None

    prompt_loop = _prompt_loop.get()
    defer_erase = install_application_frames(app)
    if prompt_loop is not None:
        defer_erase()

    async def watch() -> None:
        while closed is not None and not closed.is_set():
            await asyncio.sleep(0.05)
        if not app.is_done:
            app.exit()

    def start_watch() -> None:
        if closed is not None:
            app.create_background_task(watch())

    async def run_in_prompt_loop() -> T:
        await wait_for_terminal_output(app.output)
        return await app.run_async(pre_run=start_watch)

    if prompt_loop is not None:
        return asyncio.run_coroutine_threadsafe(run_in_prompt_loop(), prompt_loop).result()
    return app.run() if closed is None else app.run(pre_run=start_watch)


async def collect_modal[T](collect: Callable[[], T], closed: Event, *, return_to_prompt: bool = False) -> T:
    token = _prompt_loop.set(asyncio.get_running_loop() if return_to_prompt else None)
    try:
        worker = asyncio.create_task(asyncio.to_thread(collect))
    finally:
        _prompt_loop.reset(token)
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        closed.set()
        # The reader must release stdin before the prompt resumes.
        await worker
        raise
