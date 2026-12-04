"""Authentication module.

Includes OAuth helpers for various providers.
"""

from importlib import import_module
from typing import TYPE_CHECKING

from klaude_code.auth.env import (
    delete_auth_env,
    get_auth_env,
    list_auth_env,
    set_auth_env,
)

if TYPE_CHECKING:
    from klaude_code.auth.chatgpt import (
        ChatGPTAuthError,
        ChatGPTAuthState,
        ChatGPTNotLoggedInError,
        ChatGPTOAuth,
        ChatGPTOAuthError,
        ChatGPTTokenExpiredError,
        ChatGPTTokenManager,
    )
    from klaude_code.auth.xai import (
        XaiAuthState,
        XaiDeviceCode,
        XaiNotLoggedInError,
        XaiOAuth,
        XaiOAuthError,
        XaiTokenExpiredError,
        XaiTokenManager,
    )

_LAZY_EXPORTS: dict[str, tuple[str, str]] = {
    "ChatGPTAuthError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTAuthError"),
    "ChatGPTAuthState": ("klaude_code.auth.chatgpt.token_manager", "ChatGPTAuthState"),
    "ChatGPTNotLoggedInError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTNotLoggedInError"),
    "ChatGPTOAuth": ("klaude_code.auth.chatgpt.oauth", "ChatGPTOAuth"),
    "ChatGPTOAuthError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTOAuthError"),
    "ChatGPTTokenExpiredError": ("klaude_code.auth.chatgpt.exceptions", "ChatGPTTokenExpiredError"),
    "ChatGPTTokenManager": ("klaude_code.auth.chatgpt.token_manager", "ChatGPTTokenManager"),
    "XaiAuthState": ("klaude_code.auth.xai.token_manager", "XaiAuthState"),
    "XaiDeviceCode": ("klaude_code.auth.xai.oauth", "XaiDeviceCode"),
    "XaiNotLoggedInError": ("klaude_code.auth.xai.exceptions", "XaiNotLoggedInError"),
    "XaiOAuth": ("klaude_code.auth.xai.oauth", "XaiOAuth"),
    "XaiOAuthError": ("klaude_code.auth.xai.exceptions", "XaiOAuthError"),
    "XaiTokenExpiredError": ("klaude_code.auth.xai.exceptions", "XaiTokenExpiredError"),
    "XaiTokenManager": ("klaude_code.auth.xai.token_manager", "XaiTokenManager"),
}

__all__ = [
    "ChatGPTAuthError",
    "ChatGPTAuthState",
    "ChatGPTNotLoggedInError",
    "ChatGPTOAuth",
    "ChatGPTOAuthError",
    "ChatGPTTokenExpiredError",
    "ChatGPTTokenManager",
    "XaiAuthState",
    "XaiDeviceCode",
    "XaiNotLoggedInError",
    "XaiOAuth",
    "XaiOAuthError",
    "XaiTokenExpiredError",
    "XaiTokenManager",
    "delete_auth_env",
    "get_auth_env",
    "list_auth_env",
    "set_auth_env",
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
