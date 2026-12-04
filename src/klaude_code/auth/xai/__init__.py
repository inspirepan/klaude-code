"""xAI OAuth authentication."""

from importlib import import_module
from typing import TYPE_CHECKING

from .exceptions import XaiNotLoggedInError, XaiOAuthError, XaiTokenExpiredError
from .token_manager import XaiAuthState, XaiTokenManager

if TYPE_CHECKING:
    from .oauth import XaiDeviceCode, XaiOAuth

__all__ = [
    "XaiAuthState",
    "XaiDeviceCode",
    "XaiNotLoggedInError",
    "XaiOAuth",
    "XaiOAuthError",
    "XaiTokenExpiredError",
    "XaiTokenManager",
]


def __getattr__(name: str) -> object:
    if name in {"XaiDeviceCode", "XaiOAuth"}:
        value = getattr(import_module("klaude_code.auth.xai.oauth"), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
