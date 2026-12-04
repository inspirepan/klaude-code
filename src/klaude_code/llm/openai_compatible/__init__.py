from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import OpenAICompatibleClient

__all__ = ["OpenAICompatibleClient"]


def __getattr__(name: str) -> object:
    if name == "OpenAICompatibleClient":
        value = getattr(import_module(".client", __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
