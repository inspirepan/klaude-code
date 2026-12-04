"""Sign in with ChatGPT authentication helpers."""

from importlib import import_module
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from klaude_code.auth.chatgpt.exceptions import (
        ChatGPTAuthError,
        ChatGPTNotLoggedInError,
        ChatGPTOAuthError,
        ChatGPTTokenExpiredError,
    )
    from klaude_code.auth.chatgpt.oauth import ChatGPTOAuth
    from klaude_code.auth.chatgpt.token_manager import ChatGPTAuthState, ChatGPTTokenManager

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ChatGPTAuthError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTAuthError"),
    "ChatGPTAuthState": ("klaude_code.auth.chatgpt.token_manager", "ChatGPTAuthState"),
    "ChatGPTNotLoggedInError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTNotLoggedInError"),
    "ChatGPTOAuth": ("klaude_code.auth.chatgpt.oauth", "ChatGPTOAuth"),
    "ChatGPTOAuthError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTOAuthError"),
    "ChatGPTTokenExpiredError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTTokenExpiredError"),
    "ChatGPTTokenManager": ("klaude_code.auth.chatgpt.token_manager", "ChatGPTTokenManager"),
}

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
    target = _LAZY_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attr_name = target
    value = getattr(import_module(module_name), attr_name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
