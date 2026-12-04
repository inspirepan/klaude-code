from __future__ import annotations

import asyncio
from typing import Any

from klaude_code.tui.input.resize_watcher import ResizeWatcher


def _patch_width(monkeypatch: Any, width: dict[str, int]) -> None:
    monkeypatch.setattr(ResizeWatcher, "_current_width", staticmethod(lambda: width["value"]))


def test_resize_burst_fires_once_after_settle(monkeypatch: Any) -> None:
    async def _test() -> None:
        width = {"value": 100}
        _patch_width(monkeypatch, width)
        fired: list[int] = []
        watcher = ResizeWatcher(lambda: fired.append(width["value"]), settle_seconds=0.01)

        width["value"] = 90
        watcher.notify_resize()
        width["value"] = 80
        watcher.notify_resize()
        width["value"] = 70
        watcher.notify_resize()
        assert fired == []

        await asyncio.sleep(0.05)
        assert fired == [70]

    asyncio.run(_test())


def test_height_only_resize_does_not_fire(monkeypatch: Any) -> None:
    async def _test() -> None:
        width = {"value": 100}
        _patch_width(monkeypatch, width)
        fired: list[int] = []
        watcher = ResizeWatcher(lambda: fired.append(width["value"]), settle_seconds=0.01)

        watcher.notify_resize()
        await asyncio.sleep(0.05)
        assert fired == []

    asyncio.run(_test())


def test_drag_back_to_original_width_does_not_fire(monkeypatch: Any) -> None:
    async def _test() -> None:
        width = {"value": 100}
        _patch_width(monkeypatch, width)
        fired: list[int] = []
        watcher = ResizeWatcher(lambda: fired.append(width["value"]), settle_seconds=0.01)

        width["value"] = 60
        watcher.notify_resize()
        width["value"] = 100
        watcher.notify_resize()
        await asyncio.sleep(0.05)
        assert fired == []

    asyncio.run(_test())


def test_each_settled_width_change_fires(monkeypatch: Any) -> None:
    async def _test() -> None:
        width = {"value": 100}
        _patch_width(monkeypatch, width)
        fired: list[int] = []
        watcher = ResizeWatcher(lambda: fired.append(width["value"]), settle_seconds=0.01)

        width["value"] = 80
        watcher.notify_resize()
        await asyncio.sleep(0.05)
        width["value"] = 120
        watcher.notify_resize()
        await asyncio.sleep(0.05)
        assert fired == [80, 120]

    asyncio.run(_test())


def test_cancel_suppresses_pending_settle(monkeypatch: Any) -> None:
    async def _test() -> None:
        width = {"value": 100}
        _patch_width(monkeypatch, width)
        fired: list[int] = []
        watcher = ResizeWatcher(lambda: fired.append(width["value"]), settle_seconds=0.01)

        width["value"] = 80
        watcher.notify_resize()
        watcher.cancel()
        await asyncio.sleep(0.05)
        assert fired == []

    asyncio.run(_test())


def test_width_change_repaints_without_recent_activity(monkeypatch: Any) -> None:
    async def _test() -> None:
        width = {"value": 100}
        _patch_width(monkeypatch, width)
        fired: list[int] = []
        watcher = ResizeWatcher(lambda: fired.append(width["value"]), settle_seconds=0.01)

        width["value"] = 80
        watcher.notify_resize()
        await asyncio.sleep(0.05)
        assert fired == [80]

    asyncio.run(_test())


def test_duplicate_terminal_size_does_not_restart_settle() -> None:
    from prompt_toolkit.data_structures import Size

    async def scenario() -> None:
        fired = asyncio.Event()
        watcher = ResizeWatcher(fired.set, settle_seconds=0.1, initial_width=100)
        size = Size(rows=25, columns=90)
        watcher.notify_resize(size)
        settle = watcher._handle
        assert settle is not None
        watcher.notify_resize(size)
        assert watcher._handle is settle
        await asyncio.wait_for(fired.wait(), 1)
        watcher.notify_resize(size)
        assert watcher._handle is None

    asyncio.run(scenario())
