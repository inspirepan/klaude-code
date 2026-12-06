"""Interactive /login and /logout slash commands."""

from __future__ import annotations

import asyncio
from collections.abc import Callable

import typer

from klaude_code.app.auth_flow import execute_login, execute_logout
from klaude_code.protocol import events, message

from .auth_selector import select_provider
from .command_abc import Agent, CommandABC, CommandResult
from .types import CommandName


def _notice(session_id: str, content: str, *, is_error: bool = False) -> CommandResult:
    return CommandResult(events=[events.NoticeEvent(session_id=session_id, content=content, is_error=is_error)])


async def _run_auth_command(
    *,
    session_id: str,
    raw_provider: str,
    label: str,
    pick_provider: Callable[[], str | None],
    execute: Callable[[str], bool | None],
) -> CommandResult:
    provider: str | None = raw_provider.strip() or None
    if provider is None:
        try:
            provider = await asyncio.to_thread(pick_provider)
        except KeyboardInterrupt:
            provider = None
        if provider is None:
            return _notice(session_id, "(cancelled)")

    try:
        completed = execute(provider)
    except (KeyboardInterrupt, typer.Abort):
        return _notice(session_id, "(cancelled)")
    except typer.Exit as exc:
        if exc.exit_code not in (None, 0):
            return _notice(session_id, f"{label} failed (exit code: {exc.exit_code}).", is_error=True)
        return _notice(session_id, "(cancelled)")

    if completed is False:
        return _notice(session_id, "(cancelled)")
    return _notice(session_id, f"{label} flow completed.")


class LoginCommand(CommandABC):
    """Login to OAuth providers or configure API keys."""

    @property
    def name(self) -> CommandName:
        return CommandName.LOGIN

    @property
    def summary(self) -> str:
        return "Login to provider or configure API key"

    @property
    def is_interactive(self) -> bool:
        return True

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "provider"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        return await _run_auth_command(
            session_id=agent.session.id,
            raw_provider=user_input.text,
            label="Login",
            pick_provider=select_provider,
            execute=execute_login,
        )


class LogoutCommand(CommandABC):
    """Logout from OAuth providers."""

    @property
    def name(self) -> CommandName:
        return CommandName.LOGOUT

    @property
    def summary(self) -> str:
        return "Logout from provider"

    @property
    def is_interactive(self) -> bool:
        return True

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "provider"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        return await _run_auth_command(
            session_id=agent.session.id,
            raw_provider=user_input.text,
            label="Logout",
            pick_provider=lambda: select_provider(
                include_api_keys=True,
                configured_only=True,
                prompt="Select provider to logout:",
            ),
            execute=execute_logout,
        )
