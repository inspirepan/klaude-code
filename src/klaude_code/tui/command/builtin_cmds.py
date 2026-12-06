"""Simple slash commands that dispatch a single operation or local UI event."""

from __future__ import annotations

import os

from klaude_code.prompts.grilling import GRILLING_PROMPT
from klaude_code.protocol import events, message, op

from .command_abc import Agent, CommandABC, CommandResult
from .types import CommandName


class CompactCommand(CommandABC):
    @property
    def name(self) -> CommandName:
        return CommandName.COMPACT

    @property
    def summary(self) -> str:
        return "Clear conversation history but keep a summary in context"

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "instructions"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        focus = user_input.text.strip() if user_input.text else None
        return CommandResult(
            operations=[
                op.CompactSessionOperation(
                    session_id=agent.session.id,
                    reason="manual",
                    focus=focus or None,
                )
            ]
        )


class RefreshTerminalCommand(CommandABC):
    """Refresh terminal display."""

    @property
    def name(self) -> CommandName:
        return CommandName.REFRESH_TERMINAL

    @property
    def summary(self) -> str:
        return "Refresh terminal display"

    @property
    def is_interactive(self) -> bool:
        return True

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        return CommandResult(events=[events.RefreshDisplayEvent(session_id=agent.session.id)])


class NewCommand(CommandABC):
    """Start a new conversation in a fresh session."""

    @property
    def name(self) -> CommandName:
        return CommandName.NEW

    @property
    def summary(self) -> str:
        return "Start a new session"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        os.system("cls" if os.name == "nt" else "clear")
        return CommandResult(operations=[op.ClearSessionOperation(session_id=agent.session.id)])


class ModelCommand(CommandABC):
    """Display or change the model configuration."""

    @property
    def name(self) -> CommandName:
        return CommandName.MODEL

    @property
    def summary(self) -> str:
        return "Switch model & effort"

    @property
    def is_interactive(self) -> bool:
        return True

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "model name"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        initial_search_text = user_input.text.strip() or None
        return CommandResult(
            operations=[
                op.RequestModelOperation(
                    session_id=agent.session.id,
                    initial_search_text=initial_search_text,
                    save_as_default=True,
                )
            ]
        )


class SubAgentModelCommand(CommandABC):
    """Configure models for sub-agents, compact model, and fast model."""

    @property
    def name(self) -> CommandName:
        return CommandName.SUB_AGENT_MODEL

    @property
    def summary(self) -> str:
        return "Configure default sub-agent models"

    @property
    def is_interactive(self) -> bool:
        return True

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        return CommandResult(
            operations=[op.RequestSubAgentModelOperation(session_id=agent.session.id, save_as_default=True)]
        )


class StatusCommand(CommandABC):
    """Display session usage statistics."""

    @property
    def name(self) -> CommandName:
        return CommandName.STATUS

    @property
    def summary(self) -> str:
        return "Show session status"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        return CommandResult(operations=[op.GetSessionStatsOperation(session_id=agent.session.id)])


class ContextCommand(CommandABC):
    """Display estimated context-window usage by category."""

    @property
    def name(self) -> CommandName:
        return CommandName.CONTEXT

    @property
    def summary(self) -> str:
        return "Show context window usage"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        return CommandResult(operations=[op.GetContextUsageOperation(session_id=agent.session.id)])


class ContinueCommand(CommandABC):
    """Continue agent execution without adding a new user message."""

    @property
    def name(self) -> CommandName:
        return CommandName.CONTINUE

    @property
    def summary(self) -> str:
        return "Continue current session without a new user message"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        if agent.session.messages_count == 0:
            return CommandResult(
                events=[
                    events.NoticeEvent(
                        session_id=agent.session.id,
                        content="Cannot continue: no conversation history. Start a conversation first.",
                        is_error=True,
                    )
                ]
            )
        return CommandResult(operations=[op.ContinueAgentOperation(session_id=agent.session.id)])


class RecapCommand(CommandABC):
    @property
    def name(self) -> CommandName:
        return CommandName.RECAP

    @property
    def summary(self) -> str:
        return "Generate a 'while you were away' recap for the current session"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        return CommandResult(
            operations=[
                op.GenerateAwaySummaryOperation(
                    session_id=agent.session.id,
                    source="manual",
                )
            ]
        )


class GrillMeCommand(CommandABC):
    """Stress-test a plan, decision, or idea through an interactive interview."""

    @property
    def name(self) -> CommandName:
        return CommandName.GRILL_ME

    @property
    def summary(self) -> str:
        return "Stress-test a plan, decision, or idea through relentless questions"

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "plan, decision, or idea"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        topic = user_input.text.strip()
        prompt = GRILLING_PROMPT
        if topic:
            prompt = f"{prompt}\n\nTopic to grill me about:\n{topic}"
        return CommandResult(
            operations=[
                op.RunAgentOperation(
                    session_id=agent.session.id,
                    input=message.UserInputPayload(text=prompt, images=user_input.images),
                )
            ]
        )


class BtwCommand(CommandABC):
    """Ask a question on the side without touching the running task."""

    @property
    def name(self) -> CommandName:
        return CommandName.BTW

    @property
    def summary(self) -> str:
        return "Ask a side question about the current context, without disturbing the task"

    @property
    def support_addition_params(self) -> bool:
        return True

    @property
    def placeholder(self) -> str:
        return "question"

    @property
    def runs_in_background(self) -> bool:
        return True

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        return CommandResult(
            operations=[
                op.AskSideQuestionOperation(
                    session_id=agent.session.id,
                    question=user_input.text,
                )
            ]
        )


class StopCommand(CommandABC):
    @property
    def name(self) -> CommandName:
        return CommandName.STOP

    @property
    def summary(self) -> str:
        return "Stop session tasks (including agents) and clear queued messages"

    @property
    def runs_in_background(self) -> bool:
        return True

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del user_input
        return CommandResult(operations=[op.StopAllTasksOperation(session_id=agent.session.id)])


class ExitCommand(CommandABC):
    @property
    def name(self) -> CommandName:
        return CommandName.EXIT

    @property
    def summary(self) -> str:
        return "Exit Klaude, stopping owned tasks after confirmation"

    async def run(self, agent: Agent, user_input: message.UserInputPayload) -> CommandResult:
        del agent, user_input
        # The runner handles exit before busy-time queueing or dispatch.
        return CommandResult()
