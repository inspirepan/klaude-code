# pyright: reportPrivateUsage=false, reportUnusedFunction=false

"""Tests for command registry dispatch matching."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest

from klaude_code.protocol import message, op
from klaude_code.tui import command
from klaude_code.tui.command import registry
from klaude_code.tui.command.command_abc import Agent, CommandABC, CommandResult
from klaude_code.tui.command.types import CommandName


def arun(coro: Any) -> Any:
    """Helper to run async coroutines."""

    return asyncio.run(coro)


class _DummyCommand(CommandABC):
    def __init__(self, name: CommandName | str, action_text: str, *, interactive: bool = False):
        self._name = name
        self._action_text = action_text
        self._interactive = interactive

    @property
    def name(self) -> CommandName | str:
        return self._name

    @property
    def summary(self) -> str:
        return "dummy"

    @property
    def is_interactive(self) -> bool:
        return self._interactive

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del agent  # unused
        return CommandResult(
            operations=[
                op.RunAgentOperation(
                    session_id="dummy",
                    input=message.UserInputPayload(
                        text=f"{self._action_text}:{user_input.text}", images=user_input.images
                    ),
                )
            ]
        )


class _DummyAgent:
    # Only needed for error-path in dispatch; not used in these tests.
    session = type("Sess", (), {"id": "dummy"})()  # type: ignore[assignment]
    profile = None


@pytest.fixture
def _isolated_registry(monkeypatch: pytest.MonkeyPatch) -> dict[CommandName | str, CommandABC]:
    monkeypatch.setattr(registry, "_ensure_commands_loaded", lambda: None)
    commands_map: dict[CommandName | str, CommandABC] = {}
    monkeypatch.setattr(registry, "_COMMANDS", commands_map)
    return commands_map


def test_dispatch_prefix_prefers_base_command_when_other_is_extension(
    _isolated_registry: dict[CommandName | str, CommandABC],
) -> None:
    _isolated_registry[CommandName.COMPACT] = _DummyCommand(CommandName.COMPACT, "compact")
    _isolated_registry["compact-doc"] = _DummyCommand(
        "compact-doc",
        "compact-doc",
    )

    result = arun(
        registry.dispatch_command(
            message.UserInputPayload(text="/comp foo"), cast(Agent, _DummyAgent()), submission_id="s1"
        )
    )
    assert result.operations is not None
    assert isinstance(result.operations[0], op.RunAgentOperation)
    assert result.operations[0].input.text == "compact:foo"


def test_dispatch_prefix_can_target_extension_command(
    _isolated_registry: dict[CommandName | str, CommandABC],
) -> None:
    _isolated_registry[CommandName.COMPACT] = _DummyCommand(CommandName.COMPACT, "compact")
    _isolated_registry["compact-doc"] = _DummyCommand(
        "compact-doc",
        "compact-doc",
    )

    result = arun(
        registry.dispatch_command(
            message.UserInputPayload(text="/compact-d bar"), cast(Agent, _DummyAgent()), submission_id="s1"
        )
    )
    assert result.operations is not None
    assert isinstance(result.operations[0], op.RunAgentOperation)
    assert result.operations[0].input.text == "compact-doc:bar"


def test_slash_command_name_supports_prefix_match(
    _isolated_registry: dict[CommandName | str, CommandABC],
) -> None:
    _isolated_registry[CommandName.COMPACT] = _DummyCommand(CommandName.COMPACT, "compact")
    _isolated_registry["compact-doc"] = _DummyCommand(
        "compact-doc",
        "compact-doc",
    )

    assert registry.is_slash_command_name("comp") is True
    assert registry.is_slash_command_name("compact-d") is True


def test_dispatch_ambiguous_prefix_falls_back_to_agent(
    _isolated_registry: dict[CommandName | str, CommandABC],
) -> None:
    _isolated_registry["exit"] = _DummyCommand("exit", "exit")
    _isolated_registry["export"] = _DummyCommand("export", "export")

    result = arun(
        registry.dispatch_command(
            message.UserInputPayload(text="/ex something"), cast(Agent, _DummyAgent()), submission_id="s1"
        )
    )
    assert result.operations is not None
    assert isinstance(result.operations[0], op.RunAgentOperation)
    assert result.operations[0].input.text == "/ex something"


def test_exit_uses_registered_prefix_resolution(
    _isolated_registry: dict[CommandName | str, CommandABC],
) -> None:
    from klaude_code.tui.command.builtin_cmds import ExitCommand

    registry.register(ExitCommand())
    assert registry.is_exit_command("/exit")
    assert registry.is_exit_command("/ex")
    assert not registry.is_exit_command("/exited")
    assert not registry.is_exit_command("exit")

    registry.register(_DummyCommand("example", "example"))
    assert not registry.is_exit_command("/ex")
    assert registry.is_exit_command("/exit")


def test_command_loading_can_retry_without_partial_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.tui.command import builtin_cmds
    from klaude_code.tui.command.copy_cmd import CopyCommand

    commands_map: dict[CommandName | str, CommandABC] = {}
    monkeypatch.setattr(registry, "_COMMANDS", commands_map)
    monkeypatch.setattr(command, "_commands_loaded", False)

    assert command.CopyCommand is CopyCommand
    with pytest.raises(AttributeError, match="MissingCommand"):
        _ = command.MissingCommand
    assert not command._commands_loaded
    assert commands_map == {}

    class FailingExitCommand(builtin_cmds.ExitCommand):
        def __init__(self) -> None:
            raise RuntimeError("command construction failed")

    with monkeypatch.context() as failure:
        failure.setattr(builtin_cmds, "ExitCommand", FailingExitCommand)
        with pytest.raises(RuntimeError, match="command construction failed"):
            command.get_commands()

    assert commands_map == {}
    assert not command._commands_loaded

    loaded = command.get_commands()
    assert [info.name for info in command.get_command_info_list()] == [
        "copy",
        "compact",
        "fork-session",
        "rewind",
        "refresh-terminal",
        "new",
        "model",
        "manage-providers",
        "sub-agent-model",
        "status",
        "context",
        "login",
        "logout",
        "continue",
        "recap",
        "grill-me",
        "btw",
        "tasks",
        "stop",
        "exit",
    ]
    assert isinstance(loaded[CommandName.COPY], CopyCommand)
    assert command._commands_loaded
    assert all(command.get_commands()[name] is instance for name, instance in loaded.items())
