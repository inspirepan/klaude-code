"""Shared auth login/logout flows used by CLI and TUI commands."""

from __future__ import annotations

import datetime
from typing import TYPE_CHECKING

import typer

from klaude_code.log import log

if TYPE_CHECKING:
    from klaude_code.config.builtin_config import ApiKeyInfo


def _configure_api_key(env_var: str) -> bool:
    """Configure a specific API key. Returns False when the user declines the update."""
    import os

    from klaude_code.auth.env import get_auth_env, set_auth_env

    def _mask_secret(value: str, *, head: int = 8, tail: int = 6) -> str:
        token = value.strip()
        if not token:
            return "***"
        if len(token) <= head + tail:
            if len(token) <= 4:
                return "***"
            return f"{token[:2]}…{token[-2:]}"
        return f"{token[:head]}…{token[-tail:]}"

    current_value = os.environ.get(env_var) or get_auth_env(env_var)
    if current_value:
        masked = _mask_secret(current_value)
        log(f"Current {env_var}: {masked}")
        if not typer.confirm("Do you want to update it?"):
            return False

    api_key = typer.prompt(f"Enter {env_var}", hide_input=True)
    if not api_key.strip():
        log(("Error: API key cannot be empty", "red"))
        raise typer.Exit(1)

    set_auth_env(env_var, api_key.strip())
    log((f"{env_var} saved successfully!", "green"))
    return True


def _configure_aws_bedrock() -> bool:
    """Configure AWS Bedrock credentials. Returns False when no field was written."""
    import os

    from klaude_code.auth.env import get_auth_env, set_auth_env

    def _mask_secret(value: str, *, head: int = 8, tail: int = 6) -> str:
        token = value.strip()
        if not token:
            return "***"
        if len(token) <= head + tail:
            if len(token) <= 4:
                return "***"
            return f"{token[:2]}…{token[-2:]}"
        return f"{token[:head]}…{token[-tail:]}"

    fields: list[tuple[str, str, bool]] = [
        ("AWS_BEDROCK_ACCESS_KEY_ID", "Enter AWS_BEDROCK_ACCESS_KEY_ID", False),
        ("AWS_BEDROCK_SECRET_ACCESS_KEY", "Enter AWS_BEDROCK_SECRET_ACCESS_KEY", True),
        ("AWS_BEDROCK_REGION", "Enter AWS_BEDROCK_REGION (e.g. us-east-1)", False),
    ]

    changed = False
    for env_var, prompt, is_secret in fields:
        current_value = os.environ.get(env_var) or get_auth_env(env_var)
        if current_value:
            display = _mask_secret(current_value) if is_secret else current_value
            log(f"Current {env_var}: {display}")
            if not typer.confirm("Do you want to update it?"):
                continue

        value = typer.prompt(prompt, hide_input=is_secret)
        if not value.strip():
            log((f"Error: {env_var} cannot be empty", "red"))
            raise typer.Exit(1)

        set_auth_env(env_var, value.strip())
        changed = True

    if changed:
        log(("AWS Bedrock credentials saved successfully!", "green"))
    return changed


def _format_utc_timestamp(timestamp: int) -> str:
    expires_dt = datetime.datetime.fromtimestamp(timestamp, tz=datetime.UTC)
    return expires_dt.strftime("%Y-%m-%d %H:%M:%S UTC")


def execute_login(provider: str) -> bool:
    """Login to an OAuth provider or configure an API key provider.

    Returns True when credentials were written, False when the user declined
    at a confirmation prompt and nothing changed.
    """
    match provider.lower():
        case "chatgpt":
            from klaude_code.auth.chatgpt.oauth import ChatGPTOAuth
            from klaude_code.auth.chatgpt.token_manager import ChatGPTTokenManager

            token_manager = ChatGPTTokenManager()

            if token_manager.is_logged_in():
                state = token_manager.get_state()
                if state and not state.is_expired():
                    log(("You are already signed in with ChatGPT.", "green"))
                    log(f"  Expires: {_format_utc_timestamp(state.expires_at)}")
                    if not typer.confirm("Do you want to sign in again?"):
                        return False

            log("Starting Sign in with ChatGPT…")
            log("A browser window will open for authentication.")

            try:
                state = ChatGPTOAuth(token_manager).login()
                log(("Login successful!", "green"))
                log(f"  Expires: {_format_utc_timestamp(state.expires_at)}")
            except Exception as e:
                log((f"Login failed: {e}", "red"))
                raise typer.Exit(1) from None
            return True
        case "aws-bedrock" | "aws_bedrock" | "bedrock":
            return _configure_aws_bedrock()
        case _:
            key_info = _match_supported_api_key(provider)
            if key_info is not None:
                return _configure_api_key(key_info.env_var)
            log((f"Error: Unknown provider '{provider}'", "red"))
            raise typer.Exit(1)


def _match_supported_api_key(provider: str) -> ApiKeyInfo | None:
    """Match a CLI/TUI provider selector against SUPPORTED_API_KEYS."""
    from klaude_code.config.builtin_config import SUPPORTED_API_KEYS

    provider_lower = provider.lower()
    provider_normalized = provider_lower.replace("-", " ").replace("_", " ")
    provider_upper = provider.upper()
    for key_info in SUPPORTED_API_KEYS:
        name_lower = key_info.name.lower()
        if provider_upper in key_info.all_env_vars or name_lower in {provider_lower, provider_normalized}:
            return key_info
        if name_lower.startswith(provider_normalized) or provider_normalized in name_lower.split():
            return key_info
    return None


def _remove_auth_env(env_vars: tuple[str, ...], label: str) -> None:
    """Remove configured auth env vars for a provider from klaude-auth.json."""
    from klaude_code.auth.env import delete_auth_env, get_auth_env

    configured_vars = [env_var for env_var in env_vars if get_auth_env(env_var)]
    if not configured_vars:
        log(f"No configured {env_vars[0]} found.")
        return

    vars_display = ", ".join(configured_vars)
    if typer.confirm(f"Are you sure you want to remove configured {label} ({vars_display})?"):
        for env_var in configured_vars:
            delete_auth_env(env_var)
        log((f"Removed configured {vars_display}.", "green"))


def execute_logout(provider: str) -> None:
    """Logout from a provider."""
    match provider.lower():
        case "chatgpt":
            from klaude_code.auth.chatgpt.token_manager import ChatGPTTokenManager

            token_manager = ChatGPTTokenManager()

            if not token_manager.is_logged_in():
                log("You are not signed in with ChatGPT.")
                return

            if typer.confirm("Are you sure you want to sign out of ChatGPT?"):
                token_manager.delete()
                log(("Signed out of ChatGPT.", "green"))
        case "github-copilot" | "copilot":
            from klaude_code.auth.removed_provider import delete_removed_github_copilot_auth_state

            if delete_removed_github_copilot_auth_state():
                log(("Removed legacy GitHub Copilot auth state.", "green"))
            else:
                log("No legacy GitHub Copilot auth state found.")
        case "aws-bedrock" | "aws_bedrock" | "bedrock":
            from klaude_code.auth.env import delete_auth_env, get_auth_env

            bedrock_vars = (
                "AWS_BEDROCK_ACCESS_KEY_ID",
                "AWS_BEDROCK_SECRET_ACCESS_KEY",
                "AWS_BEDROCK_REGION",
            )
            has_any = any(get_auth_env(v) for v in bedrock_vars)
            if not has_any:
                log("No configured AWS Bedrock credentials found.")
                return

            if typer.confirm("Are you sure you want to remove configured AWS Bedrock credentials?"):
                for v in bedrock_vars:
                    delete_auth_env(v)
                log(("Removed configured AWS Bedrock credentials.", "green"))
        case _:
            key_info = _match_supported_api_key(provider)
            if key_info is not None:
                _remove_auth_env(key_info.all_env_vars, key_info.name)
            else:
                log((f"Error: Unknown provider '{provider}'", "red"))
                raise typer.Exit(1)
