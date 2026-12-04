"""Sign in with ChatGPT authentication helpers."""

from importlib import import_module
from typing import TYPE_CHECKING

from klaude_code.auth.chatgpt.exceptions import (
    ChatGPTAuthError,
    ChatGPTNotLoggedInError,
    ChatGPTOAuthError,
    ChatGPTTokenExpiredError,
)
from klaude_code.auth.chatgpt.token_manager import ChatGPTAuthState, ChatGPTTokenManager

if TYPE_CHECKING:
    from klaude_code.auth.chatgpt.oauth import ChatGPTOAuth

__all__ = [
    "ChatGPTAuthError",
    "ChatGPTAuthState",
    "ChatGPTNotLoggedInError",
    "ChatGPTOAuth",
    "ChatGPTOAuthError",
    "ChatGPTTokenExpiredError",
    "ChatGPTTokenManager",
]


def __getattr__(name: str) -> object:
    if name == "ChatGPTOAuth":
        value = getattr(import_module("klaude_code.auth.chatgpt.oauth"), name)
        globals()[name] = value
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
