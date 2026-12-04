from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .client import AnthropicClient

__all__ = ["AnthropicClient"]


def __getattr__(name: str) -> object:
    if name == "AnthropicClient":
        value = getattr(import_module(".client", __name__), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
