"""Application-layer runtime helpers.

This package coordinates core execution (RuntimeFacade) with frontend displays.
Terminal-specific rendering and input handling live in `klaude_code.tui`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .runtime import AppInitConfig

__all__ = [
    "AppInitConfig",
]


def __getattr__(name: str) -> type[AppInitConfig]:
    if name == "AppInitConfig":
        from .runtime import AppInitConfig

        return AppInitConfig
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
