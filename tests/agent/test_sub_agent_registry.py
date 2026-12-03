from __future__ import annotations

import asyncio
import io
import json
import os
import subprocess
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from rich.console import Console

import klaude_code.agent.runtime.agent_ops as agent_ops_runtime
import klaude_code.agent.runtime.sub_agent as sub_agent_runtime
import klaude_code.tool as core_tool
from klaude_code.agent.agent import Agent
from klaude_code.agent.agent_profile import AgentProfile, load_agent_tools
from klaude_code.agent.runtime.llm import LLMClients
from klaude_code.agent.runtime.sub_agent import SubAgentLauncher
from klaude_code.agent.runtime.task_manager import TaskManager
from klaude_code.agent.session_stats import accumulate_session_usage
from klaude_code.app.runtime_facade import RuntimeFacade
from klaude_code.config.config import Config, ModelConfig, ProviderConfig
from klaude_code.control.event_bus import EventBus, EventSubscription
from klaude_code.control.user_interaction import PendingUserInteractionRequest
from klaude_code.llm.client import LLMClientABC, LLMStreamABC
from klaude_code.protocol import events, llm_param, message, op, tools, user_interaction
from klaude_code.protocol.background_task import TaskRequest, format_task_response
from klaude_code.protocol.models import SessionIdUIExtra, SubAgentState, TaskMetadataItem, Usage
from klaude_code.protocol.sub_agent import SubAgentResult, is_sub_agent_tool
from klaude_code.session.session import Session
from klaude_code.tool import ToolABC, WriteTool, get_tool_schemas
from klaude_code.tool.agent_tool import AgentTool
from klaude_code.tool.core.abc import ToolConcurrencyPolicy, ToolMetadata
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.core.runner import ToolCallRequest, ToolExecutionResult, ToolExecutor
from klaude_code.tool.manage_tasks_tool import ManageTasksTool
from klaude_code.tui.commands import PromptStatusLine
from klaude_code.tui.machine import DisplayStateMachine
from klaude_code.tui.renderer import TUICommandRenderer


def _tool_context() -> ToolContext:
    todo_context = TodoContext(get_todos=lambda: [], set_todos=lambda todos: None)
    return ToolContext(file_tracker={}, todo_context=todo_context, session_id="test", work_dir=Path("/tmp"))


def test_sub_agent_tool_visibility() -> None:
    assert is_sub_agent_tool(tools.AGENT) is True
    assert is_sub_agent_tool("Finder") is False


def test_main_agent_tools_include_registered_sub_agents() -> None:
    assert core_tool is not None  # ensure tool registry side-effects executed
    gpt5_tool_names = {schema.name for schema in load_agent_tools("gpt-5")}
    claude_tool_names = {schema.name for schema in load_agent_tools("claude-3")}

    assert tools.AGENT in gpt5_tool_names
    assert "Finder" not in gpt5_tool_names
    assert "Oracle" not in gpt5_tool_names

    assert tools.AGENT in claude_tool_names
    assert "Finder" not in claude_tool_names
    assert "Oracle" not in claude_tool_names


def test_unattended_agents_drop_ask_user_question() -> None:
    main_names = {schema.name for schema in load_agent_tools("claude-3")}
    assert tools.ASK_USER_QUESTION in main_names
    assert tools.ASK_USER_QUESTION not in {
        schema.name for schema in load_agent_tools("claude-3", allow_user_interaction=False)
    }

    general_names = {schema.name for schema in load_agent_tools("claude-3", "general-purpose")}
    assert tools.ASK_USER_QUESTION in general_names
    assert tools.ASK_USER_QUESTION not in {
        schema.name for schema in load_agent_tools("claude-3", "general-purpose", allow_user_interaction=False)
    }


def test_gpt_sub_agent_replaces_edit_and_write_with_apply_patch() -> None:
    gpt_tool_names = [schema.name for schema in load_agent_tools("gpt-4.1", "general-purpose")]
    claude_tool_names = [schema.name for schema in load_agent_tools("claude-3", "general-purpose")]

    assert tools.APPLY_PATCH in gpt_tool_names
    assert tools.EDIT not in gpt_tool_names
    assert tools.WRITE not in gpt_tool_names
    assert tools.APPLY_PATCH not in claude_tool_names
    assert tools.EDIT in claude_tool_names
    assert tools.WRITE in claude_tool_names


class _SlowSubAgentTool(ToolABC):
    """Test-only slow tool used to exercise sub-agent cancellation behavior."""

    started: asyncio.Event | None = None

    @classmethod
    def metadata(cls) -> ToolMetadata:
        return ToolMetadata(concurrency_policy=ToolConcurrencyPolicy.CONCURRENT, has_side_effects=True)

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        # Schema is not used in this test; return a minimal valid schema.
        return llm_param.ToolSchema(
            name=tools.AGENT,
            type="function",
            description="Slow sub-agent tool for cancellation tests",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        del context
        assert cls.started is not None
        cls.started.set()
        try:
            # Block until the surrounding task is cancelled.
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            # Re-raise so outer layers can observe cooperative cancellation.
            raise

        return message.ToolResultMessage(
            output_text="should not complete",
            status="success",
        )


class _BlockingFakeStream(LLMStreamABC):
    """Fake LLM stream that blocks until released, then yields a single AssistantMessage."""

    def __init__(self, response_id: str, text: str, started: asyncio.Event, release: asyncio.Event) -> None:
        self._response_id = response_id
        self._text = text
        self._started = started
        self._release = release

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        self._started.set()
        await self._release.wait()
        yield message.AssistantMessage(
            parts=[message.TextPart(text=self._text)],
            response_id=self._response_id,
            stop_reason="stop",
        )

    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


class _SingleMessageStream(LLMStreamABC):
    def __init__(self, text: str) -> None:
        self._text = text

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        yield message.AssistantMessage(
            parts=[message.TextPart(text=self._text)], response_id="resp", stop_reason="stop"
        )

    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


class _ItemsStream(LLMStreamABC):
    def __init__(self, items: list[message.LLMStreamItem]) -> None:
        self._items = items

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        for item in self._items:
            yield item

    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


class _RecordingClient(LLMClientABC):
    def __init__(self, model_id: str, response_text: str) -> None:
        super().__init__(
            llm_param.LLMConfigParameter(
                provider_name="test-provider",
                protocol=llm_param.LLMClientProtocol.OPENAI,
                api_key="test-key",
                model_id=model_id,
            )
        )
        self.response_text = response_text
        self.call_count = 0
        self.call_params: list[llm_param.LLMCallParameter] = []

    @classmethod
    def create(cls, config: llm_param.LLMConfigParameter) -> LLMClientABC:
        return cls(config.model_id or "", "created")

    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        self.call_count += 1
        self.call_params.append(param)
        return _SingleMessageStream(self.response_text)


class _ScriptedClient(LLMClientABC):
    def __init__(self, model_id: str, responses: list[list[message.LLMStreamItem]]) -> None:
        super().__init__(
            llm_param.LLMConfigParameter(
                provider_name="test-provider",
                protocol=llm_param.LLMClientProtocol.OPENAI,
                api_key="test-key",
                model_id=model_id,
            )
        )
        self._responses = list(responses)
        self.call_count = 0

    @classmethod
    def create(cls, config: llm_param.LLMConfigParameter) -> LLMClientABC:
        return cls(config.model_id or "", [])

    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        del param
        self.call_count += 1
        if not self._responses:
            raise RuntimeError("No scripted response available")
        return _ItemsStream(self._responses.pop(0))


class _TestProfileProvider:
    def __init__(self) -> None:
        self.model_names: list[str] = []

    def build_profile(
        self,
        llm_client: LLMClientABC,
        sub_agent_type: tools.SubAgentType | None = None,
        *,
        work_dir: Path,
        allow_user_interaction: bool = True,
    ) -> AgentProfile:
        del sub_agent_type, work_dir, allow_user_interaction
        self.model_names.append(llm_client.model_name)
        return AgentProfile(llm_client=llm_client, system_prompt=None, tools=[], attachments=[])


def _consume_tool_executor(executor: ToolExecutor, tool_calls: list[ToolCallRequest]) -> asyncio.Task[None]:
    async def _runner() -> None:
        async for _ in executor.run_tools(tool_calls):
            pass

    return asyncio.create_task(_runner())


def _make_facade_launcher(
    monkeypatch: pytest.MonkeyPatch,
    *,
    template_client: LLMClientABC,
    config: Config,
    override_client: LLMClientABC | None = None,
) -> tuple[EventBus, RuntimeFacade, SubAgentLauncher]:
    """Build a real facade whose launcher runs sub-agents through child actors."""
    monkeypatch.setattr(sub_agent_runtime, "load_config", lambda: config)
    monkeypatch.setattr(agent_ops_runtime, "load_config", lambda: config)
    monkeypatch.setattr(agent_ops_runtime, "clone_llm_clients", lambda clients: clients)
    if override_client is not None:
        monkeypatch.setattr(agent_ops_runtime, "create_llm_client_for_candidates", lambda candidates: override_client)
    event_bus = EventBus()
    facade = RuntimeFacade(event_bus, LLMClients(main=template_client))
    launcher = facade._operation_dispatcher._sub_agent_launcher  # pyright: ignore[reportPrivateUsage]
    return event_bus, facade, launcher


def _drain_subscription_events(subscription: EventSubscription) -> list[events.Event]:
    collected: list[events.Event] = []
    queue = subscription._queue  # pyright: ignore[reportPrivateUsage]
    while True:
        try:
            item = queue.get_nowait()
        except asyncio.QueueEmpty:
            return collected
        if isinstance(item, events.EventEnvelope):
            collected.append(item.event)


async def _run_background_sub_agent(
    facade: RuntimeFacade, launcher: SubAgentLauncher, parent: Agent, state: SubAgentState
) -> SubAgentResult:
    task = await launcher.start_sub_agent(parent, state)
    response = await facade.task_manager.manage(
        parent.session.id, parent.session.work_dir, TaskRequest(action="wait", task_id=task.ref.task_id)
    )
    result = response.tasks[0].result
    assert result is not None
    return SubAgentResult(
        task_result=response.output,
        session_id=task.ref.session_id or "",
        error=result.error,
        task_metadata=result.metadata,
        file_changes=result.file_changes,
    )


@pytest.mark.parametrize(
    "mode", ["clean", "dirty", "ignored", "commit", "stopped", "non-git", "failed-hook", "teardown"]
)
def test_isolated_sub_agent_uses_and_finalizes_detached_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    def git(directory: Path, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(directory), "-c", "user.name=Klaude", "-c", "user.email=test@example.com", *args],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    root = tmp_path / "repo"
    work_dir = root / "nested"
    work_dir.mkdir(parents=True)
    base = ""
    if mode != "non-git":
        git(root, "init", "--quiet")
        (work_dir / "tracked.txt").write_text("tracked at HEAD")
        (root / ".gitignore").write_text("build/\n")
        git(root, "add", ".")
        base = git(root, "commit-tree", git(root, "write-tree"), "-m", "base")
        git(root, "update-ref", "HEAD", base)
        (work_dir / "tracked.txt").write_text("uncommitted parent edit")
        if mode == "failed-hook":
            hooks = tmp_path / "hooks"
            hooks.mkdir()
            hook = hooks / "post-checkout"
            hook.write_text("#!/bin/sh\nexit 1\n")
            hook.chmod(0o755)
            git(root, "config", "core.hooksPath", str(hooks))

    async def test() -> None:
        replies: list[list[message.LLMStreamItem]] = []
        if mode in {"dirty", "ignored", "commit", "stopped", "teardown"}:
            command = (
                "mkdir build && printf child > build/child.txt" if mode == "ignored" else "printf child > child.txt"
            )
            if mode == "commit":
                command += (
                    " && git add child.txt && new=$(git -c user.name=Klaude -c user.email=test@example.com"
                    ' commit-tree "$(git write-tree)" -p HEAD -m child) && git update-ref HEAD "$new"'
                )
            replies.append(
                [
                    message.AssistantMessage(
                        parts=[
                            message.ToolCallPart(
                                call_id="child-edit",
                                tool_name=tools.BASH,
                                arguments_json=json.dumps({"command": command}),
                            )
                        ],
                        stop_reason="tool_use",
                    )
                ]
            )
        replies.append([message.AssistantMessage(parts=[message.TextPart(text="done")], stop_reason="stop")])
        if mode == "teardown":
            replies.append([message.AssistantMessage(parts=[message.TextPart(text="resumed")], stop_reason="stop")])
        child_waiting = asyncio.Event()

        class ChildClient(_ScriptedClient):
            async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
                if mode == "stopped" and self.call_count == 1:
                    return _BlockingFakeStream("child", "done", child_waiting, asyncio.Event())
                return await super().call(param)

        client = ChildClient("main-model", replies)
        config = Config(main_model="main-model", provider_list=[])
        _, facade, launcher = _make_facade_launcher(monkeypatch, template_client=client, config=config)
        session = Session(work_dir=work_dir)
        parent = Agent(
            session,
            AgentProfile(llm_client=client, system_prompt=None, tools=[], attachments=[]),
            task_manager=facade.task_manager,
        )
        state = SubAgentState(
            sub_agent_type="general-purpose",
            sub_agent_desc="worktree test",
            sub_agent_prompt="do the task",
            isolation="worktree",
        )
        cleaning, release_cleanup = asyncio.Event(), asyncio.Event()
        if mode == "teardown":
            stop_shell = facade.task_manager.stop_shell_tasks

            async def hold_cleanup(*args: Any, **kwargs: Any) -> None:
                cleaning.set()
                await release_cleanup.wait()
                await stop_shell(*args, **kwargs)

            monkeypatch.setattr(facade.task_manager, "stop_shell_tasks", hold_cleanup)
        try:
            if mode == "non-git":
                with pytest.raises(ValueError, match="requires a Git repository"):
                    await launcher.start_sub_agent(parent, state)
                assert client.call_count == 0
                return
            if mode == "failed-hook":
                with pytest.raises(ValueError, match="git worktree failed"):
                    await launcher.start_sub_agent(parent, state)
                assert client.call_count == 0
                assert git(root, "worktree", "list", "--porcelain").count("worktree ") == 1
                assert not list((Path.home() / ".klaude" / "worktrees" / session.id).iterdir())
                return
            task = await launcher.start_sub_agent(parent, state)
            if mode == "teardown":
                await asyncio.wait_for(cleaning.wait(), 3)
                assert task.ref.session_id is not None
                resume = op.RunAgentOperation(
                    session_id=task.ref.session_id, input=message.UserInputPayload(text="resume during cleanup")
                )
                await facade.submit(resume)
                assert await asyncio.wait_for(facade.wait_for(resume.id), 3) == "rejected"
                release_cleanup.set()
            if mode == "stopped":
                await asyncio.wait_for(child_waiting.wait(), 3)
                await asyncio.wait_for(facade.task_manager.stop_task(session.id, task.ref.task_id), 3)
            receipt = await facade.task_manager.manage(
                session.id, work_dir, TaskRequest(action="wait", task_id=task.ref.task_id)
            )
            snapshot = receipt.tasks[0]
            assert snapshot.status == ("stopped" if mode == "stopped" else "completed")
            assert snapshot.result is not None
            spawn = next(item for item in session.conversation_history if isinstance(item, message.SpawnSubAgentEntry))
            assert spawn.work_dir is not None
            child_dir = Path(spawn.work_dir)
            child_root = child_dir.parent
            assert child_dir.name == "nested" and not child_root.is_relative_to(root)
            assert not (work_dir / "child.txt").exists()
            assert (work_dir / "tracked.txt").read_text() == "uncommitted parent edit"
            if mode == "clean":
                assert snapshot.result.worktree is None and not child_root.exists()
                assert str(child_root) not in git(root, "worktree", "list", "--porcelain")
            else:
                metadata = snapshot.result.worktree
                assert metadata is not None and metadata.cleanup_error is None
                assert metadata.worktree_path == str(child_root) and metadata.base_commit == base
                assert "detached" in git(root, "worktree", "list", "--porcelain")
                artifact = "build/child.txt" if mode == "ignored" else "child.txt"
                assert (child_dir / artifact).read_text() == "child"
                assert (child_dir / "tracked.txt").read_text() == "tracked at HEAD"
                if mode in {"dirty", "stopped", "teardown"}:
                    assert metadata.git_status == "?? nested/child.txt"
                    assert git(child_root, "rev-parse", "HEAD") == base
                elif mode == "ignored":
                    assert metadata.git_status == "!! nested/build/"
                    assert git(child_root, "rev-parse", "HEAD") == base
                else:
                    assert metadata.git_status == ""
                    assert git(child_root, "rev-parse", "HEAD^") == base
                automatic = [
                    item async for item in parent.inject_pending_inputs() if isinstance(item, events.UserMessageEvent)
                ]
                assert len(automatic) == (0 if mode == "stopped" else 1)
                for text in (format_task_response(receipt), *(event.content for event in automatic)):
                    assert f"worktree_path: {child_root}" in text and f"base_commit: {base}" in text
                    assert "git_status:" in text
            if mode == "teardown":
                assert task.ref.session_id is not None
                resume = op.RunAgentOperation(
                    session_id=task.ref.session_id, input=message.UserInputPayload(text="resume after cleanup")
                )
                await facade.submit(resume)
                assert await asyncio.wait_for(facade.wait_for(resume.id), 3) == "completed"
                actor = facade.session_registry.get_session_actor(task.ref.session_id)
                child = actor.get_agent() if actor is not None else None
                assert child is not None and any(
                    isinstance(item, message.AssistantMessage) and message.join_text_parts(item.parts) == "resumed"
                    for item in child.session.conversation_history
                )
        finally:
            release_cleanup.set()
            await facade.stop()

    asyncio.run(test())


def test_stop_child_bash_after_root_exits(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def test() -> None:
        client = _ScriptedClient(
            "main-model",
            [
                [
                    message.AssistantMessage(
                        parts=[
                            message.ToolCallPart(
                                call_id="background-bash",
                                tool_name=tools.BASH,
                                arguments_json=json.dumps({"command": "sleep 60", "run_in_background": True}),
                            )
                        ],
                        stop_reason="tool_use",
                    )
                ],
                [message.AssistantMessage(parts=[message.TextPart(text="done")], stop_reason="stop")],
            ],
        )
        _, facade, launcher = _make_facade_launcher(
            monkeypatch, template_client=client, config=Config(main_model="main-model", provider_list=[])
        )
        session = Session(work_dir=tmp_path)
        parent = Agent(session, AgentProfile(llm_client=client, system_prompt=None, tools=[], attachments=[]))
        flushing, release_flush = asyncio.Event(), asyncio.Event()
        wait_for_flush = Session.wait_for_flush

        async def hold_child_flush(child: Session) -> None:
            current = asyncio.current_task()
            if (
                child.parent_session_id == session.id
                and current is not None
                and current.get_name().startswith("agent-collector:")
            ):
                flushing.set()
                await release_flush.wait()
            await wait_for_flush(child)

        monkeypatch.setattr(Session, "wait_for_flush", hold_child_flush)
        stop: asyncio.Task[None] | None = None
        try:
            task = await launcher.start_sub_agent(
                parent,
                SubAgentState(sub_agent_type="general-purpose", sub_agent_desc="Bash", sub_agent_prompt="start Bash"),
            )
            await asyncio.wait_for(flushing.wait(), 3)
            assert task.ref.session_id is not None
            actor = facade.session_registry.get_session_actor(task.ref.session_id)
            assert actor is not None and actor.snapshot().active_root_task is None
            shell = facade.task_manager.shell
            assert shell is not None
            (owned,) = await shell.list_tasks(task.ref.session_id)
            assert owned.status == "running"
            unrelated = await shell.start(
                session_id=task.ref.session_id,
                work_dir=tmp_path,
                command="sleep 60",
                description="unrelated Bash",
                timeout_ms=None,
                env=os.environ.copy(),
                background=True,
                operation_id="later-operation",
            )
            stop = asyncio.create_task(facade.task_manager.stop_task(session.id, task.ref.task_id))
            assert (await shell.wait_task(task.ref.session_id, owned.task_id, wait_ms=1500)).status == "stopped"
            assert (await shell.wait_task(task.ref.session_id, unrelated.task_id, wait_ms=0)).status == "running"
        finally:
            release_flush.set()
            if stop is not None:
                await stop
            await facade.stop()

    asyncio.run(test())


@pytest.mark.parametrize("force", [False, True])
def test_collector_pins_owner_across_close_reconfigure_and_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, force: bool
) -> None:
    async def test() -> None:
        started, release = asyncio.Event(), asyncio.Event()
        input_path = tmp_path / "input.txt"
        input_path.write_text("child input")

        class ChildStream(_BlockingFakeStream):
            async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
                started.set()
                await release.wait()
                yield message.AssistantMessage(
                    parts=message.text_parts_from_str("child report"),
                    stop_reason="stop",
                )

        class ChildClient(_RecordingClient):
            async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
                self.call_count += 1
                if self.call_count == 1:
                    return _ItemsStream(
                        [
                            message.AssistantMessage(
                                parts=[
                                    message.ToolCallPart(
                                        call_id="read-input",
                                        tool_name=tools.READ,
                                        arguments_json=json.dumps({"file_path": str(input_path)}),
                                    )
                                ],
                                stop_reason="tool_use",
                                usage=Usage(input_tokens=11, input_cost=1),
                            )
                        ]
                    )
                return ChildStream("child", "report", started, release)

        parent_client, child_client = _RecordingClient("parent", "parent done"), ChildClient("child", "")
        config = Config(
            provider_list=[
                ProviderConfig(
                    provider_name="test",
                    protocol=llm_param.LLMClientProtocol.OPENAI,
                    api_key="test-key",
                    model_list=[ModelConfig(model_name="child-model", model_id="child")],
                )
            ]
        )
        _event_bus, facade, launcher = _make_facade_launcher(
            monkeypatch, template_client=parent_client, config=config, override_client=child_client
        )
        handler = facade._operation_dispatcher._agent_operation_handler
        monkeypatch.setattr(handler, "_schedule_prompt_suggestion", lambda *_args: None)
        monkeypatch.setattr(handler, "_schedule_session_title_refresh", lambda *_args: None)
        session = Session(work_dir=tmp_path)
        session.ensure_meta_exists()
        parent = Agent(
            session,
            AgentProfile(llm_client=parent_client, system_prompt=None, tools=[], attachments=[]),
            task_manager=facade.task_manager,
        )
        actor = facade.session_registry.ensure_session_actor(session.id)
        actor.set_agent(parent)
        actor.set_llm_clients(LLMClients(main=parent_client))
        try:
            task = await launcher.start_sub_agent(
                parent,
                SubAgentState(
                    sub_agent_type="general-purpose",
                    sub_agent_desc="close race",
                    sub_agent_prompt="work",
                    model="child-model",
                ),
            )
            await asyncio.wait_for(started.wait(), 3)
            assert actor.is_idle() and actor.has_lifecycle_pins()
            assert await facade.session_registry.reclaim_idle_sessions(idle_for_seconds=0) == []
            assert not await facade.close_session(session.id)
            # Reconfiguration must reuse the pinned session, not load a second owner.
            await handler.init_agent(session.id, work_dir=tmp_path, suppress_welcome=True)
            assert actor.get_agent() is parent
            # A lifecycle pin does not reserve the root slot.
            await facade.submit_and_wait(
                op.RunAgentOperation(
                    session_id=session.id, input=message.UserInputPayload(text="new turn while child runs")
                )
            )
            async with asyncio.timeout(3):
                while actor.has_active_root_task():
                    await asyncio.sleep(0)
            assert parent_client.call_count == 1 and not release.is_set()
            if force:
                assert await facade.close_session(session.id, force=True)
                assert not actor.has_lifecycle_pins()
                assert not facade.task_manager.active_owner_ids()
                assert not facade.task_manager._collectors
            else:
                release.set()
                await facade.task_manager.manage(
                    session.id, tmp_path, TaskRequest(action="wait", task_id=task.ref.task_id)
                )
                assert not actor.has_lifecycle_pins()
                assert await facade.close_session(session.id)
            await handler.init_agent(session.id, work_dir=tmp_path, suppress_welcome=True)
            reloaded_actor = facade.session_registry.get_session_actor(session.id)
            assert reloaded_actor is not None
            reloaded = reloaded_actor.get_agent()
            assert reloaded is not None and reloaded.session is not session
            await facade.task_manager.settle_agent_results(reloaded.session)
            await facade.task_manager.settle_agent_results(reloaded.session)
            disk = Session.load(session.id, work_dir=tmp_path)
            assert accumulate_session_usage(disk).total.total_cost == 1
            assert (
                len(
                    [
                        item
                        for item in disk.conversation_history
                        if isinstance(item, TaskMetadataItem) and item.background_task_id == task.ref.task_id
                    ]
                )
                == 1
            )
            assert not any(not collector.done() for collector in facade.task_manager._collectors.values())
        finally:
            release.set()
            await facade.stop()

    asyncio.run(test())


@pytest.mark.parametrize("switch", ["clear", "fork"])
def test_session_switch_keeps_manage_tasks_available(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    async def test() -> None:
        client = _ScriptedClient(
            "parent",
            [
                [
                    message.AssistantMessage(
                        parts=[
                            message.ToolCallPart(
                                call_id="list-tasks", tool_name=tools.MANAGE_TASKS, arguments_json='{"action":"list"}'
                            )
                        ],
                        stop_reason="tool_use",
                    )
                ],
                [message.AssistantMessage(parts=message.text_parts_from_str("done"), stop_reason="stop")],
            ],
        )
        _event_bus, facade, _ = _make_facade_launcher(
            monkeypatch, template_client=client, config=Config(provider_list=[])
        )
        handler = facade._operation_dispatcher._agent_operation_handler
        provider = _TestProfileProvider()
        monkeypatch.setattr(handler, "_model_profile_provider", provider)
        original_build = provider.build_profile

        def build(
            llm_client: LLMClientABC,
            *,
            work_dir: Path,
            allow_user_interaction: bool = True,
        ) -> AgentProfile:
            profile = original_build(
                llm_client,
                work_dir=work_dir,
                allow_user_interaction=allow_user_interaction,
            )
            return AgentProfile(
                llm_client=profile.llm_client,
                system_prompt=profile.system_prompt,
                tools=get_tool_schemas([tools.MANAGE_TASKS]),
                attachments=profile.attachments,
            )

        monkeypatch.setattr(provider, "build_profile", build)
        session = Session(work_dir=tmp_path)
        actor = facade.session_registry.ensure_session_actor(session.id)
        actor.set_agent(Agent(session, build(client, work_dir=tmp_path)))
        actor.set_llm_clients(LLMClients(main=client))
        try:
            if switch == "clear":
                await handler.clear_session(session.id)
                agents = [item.get_agent() for item in facade.session_registry.list_session_actors()]
                new_agent = next(item for item in agents if item is not None and item.session.id != session.id)
            else:
                fork = session.fork()
                fork.append_history([message.UserMessage(parts=message.text_parts_from_str("fork seed"))])
                await fork.wait_for_flush()
                await handler.fork_and_switch_session(session.id, fork.id, session.id[:8])
                new_actor = facade.session_registry.get_session_actor(fork.id)
                assert new_actor is not None
                new_agent = new_actor.get_agent()
                assert new_agent is not None
            assert new_agent.task_manager is facade.task_manager
            _ = [event async for event in new_agent.run_task(message.UserInputPayload(text="list tasks"))]
            results = [
                item
                for item in new_agent.session.conversation_history
                if isinstance(item, message.ToolResultMessage) and item.tool_name == tools.MANAGE_TASKS
            ]
            assert len(results) == 1 and results[0].status == "success"
            assert results[0].output_text.endswith("No background tasks.")
        finally:
            await facade.stop()

    asyncio.run(test())


@pytest.mark.parametrize("single", [False, True], ids=["all-children", "one-task"])
def test_default_async_parent_interrupt_and_stop_owned_children(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, single: bool
) -> None:
    async def test() -> None:
        parent_waiting, parent_release = asyncio.Event(), asyncio.Event()
        child_started, child_release = asyncio.Event(), asyncio.Event()

        class ParentClient(_RecordingClient):
            async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
                self.call_count += 1
                if self.call_count == 1:
                    return _ItemsStream(
                        [
                            message.AssistantMessage(
                                parts=[
                                    message.ToolCallPart(
                                        call_id=f"spawn-{index}",
                                        tool_name=tools.AGENT,
                                        arguments_json=json.dumps(
                                            {"description": f"child {index}", "prompt": "work", "model": "child-model"}
                                        ),
                                    )
                                    for index in range(2)
                                ],
                                stop_reason="tool_use",
                            )
                        ]
                    )
                return _BlockingFakeStream("parent", "parent done", parent_waiting, parent_release)

        class ChildClient(_RecordingClient):
            async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
                self.call_count += 1

                class PartialStream(_BlockingFakeStream):
                    def get_partial_message(self) -> message.AssistantMessage | None:
                        return message.AssistantMessage(parts=[message.TextPart(text="partial child output")])

                return PartialStream("child", "child report", child_started, child_release)

        parent_client, child_client = ParentClient("parent", ""), ChildClient("child", "")
        config = Config(
            provider_list=[
                ProviderConfig(
                    provider_name="test-provider",
                    protocol=llm_param.LLMClientProtocol.OPENAI,
                    api_key="test-key",
                    model_list=[ModelConfig(model_name="child-model", model_id="child")],
                )
            ]
        )
        event_bus, facade, _ = _make_facade_launcher(
            monkeypatch, template_client=parent_client, config=config, override_client=child_client
        )
        handler = facade._operation_dispatcher._agent_operation_handler
        monkeypatch.setattr(handler, "_schedule_session_title_refresh", lambda *_args: None)
        monkeypatch.setattr(handler, "_schedule_prompt_suggestion", lambda *_args: None)
        session = Session(work_dir=tmp_path)
        parent = Agent(
            session,
            AgentProfile(
                llm_client=parent_client,
                system_prompt=None,
                attachments=[],
                tools=get_tool_schemas([tools.AGENT, tools.MANAGE_TASKS]),
            ),
            task_manager=facade.task_manager,
        )
        actor = facade.session_registry.ensure_session_actor(session.id)
        actor.set_agent(parent)
        actor.set_llm_clients(LLMClients(main=parent_client))
        try:
            await facade.submit(
                op.RunAgentOperation(session_id=session.id, input=message.UserInputPayload(text="delegate"))
            )
            await asyncio.wait_for(parent_waiting.wait(), 3)
            await asyncio.wait_for(child_started.wait(), 3)
            async with asyncio.timeout(3):
                while child_client.call_count < 2:
                    await asyncio.sleep(0)
            tasks = await facade.task_manager.list_tasks(session.id, tmp_path)
            assert len(tasks) == 2 and all(task.status == "running" for task in tasks)
            tool_results = [
                item for item in session.conversation_history if isinstance(item, message.ToolResultMessage)
            ]
            assert len(tool_results) == 2
            assert all(
                "task_id=" in item.output_text and "child report" not in item.output_text for item in tool_results
            )
            assert all(item.task_metadata is None for item in tool_results)
            await facade.submit_and_wait(op.InterruptOperation(session_id=session.id))
            assert actor.snapshot().is_idle
            assert all(task.status == "running" for task in await facade.task_manager.list_tasks(session.id, tmp_path))
            assert child_client.call_count == 2 and not child_release.is_set()
            wait_client = _ScriptedClient(
                "parent",
                [
                    [
                        message.AssistantMessage(
                            parts=[
                                message.ToolCallPart(
                                    call_id="wait-child",
                                    tool_name=tools.MANAGE_TASKS,
                                    arguments_json=TaskRequest(
                                        action="wait", task_id=tasks[0].ref.task_id
                                    ).model_dump_json(),
                                )
                            ],
                            stop_reason="tool_use",
                        )
                    ],
                    [message.AssistantMessage(parts=[message.TextPart(text="steered")], stop_reason="stop")],
                ],
            )
            parent.set_model_profile(
                AgentProfile(
                    llm_client=wait_client,
                    system_prompt=None,
                    attachments=[],
                    tools=get_tool_schemas([tools.MANAGE_TASKS]),
                )
            )
            subscription = event_bus.subscribe(session.id)
            wait_run = op.RunAgentOperation(
                session_id=session.id, input=message.UserInputPayload(text="wait for child")
            )
            await facade.submit(wait_run)
            async with asyncio.timeout(3):
                async for envelope in subscription:
                    if (
                        isinstance(envelope.event, events.ToolCallEvent)
                        and envelope.event.tool_name == tools.MANAGE_TASKS
                    ):
                        break
            await facade.submit_and_wait(
                op.SteerAgentOperation(session_id=session.id, input=message.UserInputPayload(text="change direction"))
            )
            await asyncio.wait_for(facade.wait_for(wait_run.id), 3)
            waits = [
                item
                for item in session.conversation_history
                if isinstance(item, message.ToolResultMessage) and item.call_id == "wait-child"
            ]
            assert len(waits) == 1 and "interrupted-wait; still-running" in waits[0].output_text
            assert all(task.status == "running" for task in await facade.task_manager.list_tasks(session.id, tmp_path))
            child_id = tasks[0].ref.session_id
            child_operation_id = tasks[0].ref.operation_id
            assert child_id is not None and child_operation_id is not None
            interaction = asyncio.create_task(
                facade._operation_dispatcher.request_user_interaction(
                    PendingUserInteractionRequest(
                        request_id="child-question",
                        session_id=child_id,
                        source="tool",
                        tool_call_id="question",
                        payload=user_interaction.AskUserQuestionRequestPayload(
                            questions=[
                                user_interaction.AskUserQuestionQuestion(
                                    id="q",
                                    header="choice",
                                    question="Proceed?",
                                    options=[
                                        user_interaction.AskUserQuestionOption(id="a", label="A", description="first"),
                                        user_interaction.AskUserQuestionOption(id="b", label="B", description="second"),
                                    ],
                                )
                            ]
                        ),
                    )
                )
            )
            await asyncio.sleep(0)
            child_actor = facade.session_registry.get_session_actor(child_id)
            assert child_actor is not None and child_actor.pending_request_count() == 1
            peer_session = Session(work_dir=tmp_path)
            peer_actor = facade.session_registry.ensure_session_actor(peer_session.id)
            peer_client = ChildClient("peer", "")
            peer_actor.set_agent(
                Agent(peer_session, AgentProfile(llm_client=peer_client, system_prompt=None, tools=[], attachments=[]))
            )
            peer_actor.set_llm_clients(LLMClients(main=peer_client))
            await facade.submit(
                op.RunAgentOperation(
                    session_id=peer_session.id, input=message.UserInputPayload(text="independent peer")
                )
            )
            async with asyncio.timeout(3):
                while peer_actor.snapshot().active_root_task is None:
                    await asyncio.sleep(0)
            shell = await facade.shell_task_manager.start(
                session_id=session.id,
                work_dir=tmp_path,
                command="sleep 30",
                description="independent shell",
                timeout_ms=None,
                env={},
                background=True,
            )
            child_shell = await facade.shell_task_manager.start(
                session_id=child_id,
                work_dir=tmp_path,
                command="exec sleep 30",
                description="child shell",
                timeout_ms=None,
                env={},
                background=True,
                operation_id=child_operation_id,
            )
            assert child_shell.pid is not None
            os.kill(child_shell.pid, 0)
            if single:
                context = ToolContext(
                    file_tracker={},
                    todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda _todos: None),
                    session_id=session.id,
                    work_dir=tmp_path,
                    task_control=facade.task_manager,
                )
                request = TaskRequest(action="stop", task_id=tasks[0].ref.task_id)
                result = await asyncio.wait_for(ManageTasksTool.call(request.model_dump_json(), context), 3)
                assert result.status == "success" and "Status: stopped" in result.output_text
                other_task = await facade.task_manager.manage(
                    session.id, tmp_path, TaskRequest(action="output", task_id=tasks[1].ref.task_id, view="status")
                )
                assert other_task.tasks[0].status == "running"
            await asyncio.wait_for(facade.submit_and_wait(op.StopSubAgentsOperation(session_id=session.id)), 3)
            with pytest.raises(ProcessLookupError):
                os.kill(child_shell.pid, 0)
            snapshots = await facade.task_manager.list_tasks(session.id, tmp_path)
            assert all(task.status == "stopped" for task in snapshots if task.ref.kind == "agent")
            assert next(task for task in snapshots if task.ref.task_id == shell.task_id).status == "running"
            assert await facade.task_manager.pending_results(session.id, tmp_path) == []
            assert interaction.cancelled() and child_actor.pending_request_count() == 0
            assert peer_actor.snapshot().active_root_task is not None
            assert all(
                facade.session_registry.get_session_actor(task.ref.session_id or "") is not None for task in tasks
            )
            # A subsequent explicit run is independent of the stopped run generation.
            next_run = op.RunAgentOperation(
                session_id=child_id, input=message.UserInputPayload(text="resume explicitly")
            )
            await facade.submit(next_run)
            async with asyncio.timeout(3):
                while child_actor.snapshot().active_root_task is None:
                    await asyncio.sleep(0)
            later_shell = await facade.shell_task_manager.start(
                session_id=child_id,
                work_dir=tmp_path,
                command="exec sleep 30",
                description="later shell",
                timeout_ms=None,
                env={},
                background=True,
            )
            await facade._operation_dispatcher._stop_child_run(tasks[0].ref)
            assert later_shell.pid is not None
            os.kill(later_shell.pid, 0)
            active = child_actor.snapshot().active_root_task
            assert active is not None and active.operation_id == next_run.id
            child_release.set()
            await asyncio.wait_for(facade.wait_for(next_run.id), 3)
            assert (await facade.task_manager.list_tasks(session.id, tmp_path))[0].status == "stopped"
            assert await facade.task_manager.pending_results(session.id, tmp_path) == []
        finally:
            await facade.stop()

    asyncio.run(test())


def test_collector_recovers_report_and_metadata_after_event_overflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def test() -> None:
        client = _ScriptedClient(
            "model",
            [
                [
                    *[message.AssistantTextDelta(content="part") for _ in range(20)],
                    message.AssistantMessage(
                        parts=[message.TextPart(text="final report")],
                        stop_reason="stop",
                        usage=Usage(input_tokens=10, output_tokens=5, output_cost=0.25),
                    ),
                ]
            ],
        )
        event_bus, facade, launcher = _make_facade_launcher(
            monkeypatch, template_client=client, config=Config(provider_list=[])
        )
        original_subscribe = event_bus.subscribe

        def subscribe(session_id: str | None = None) -> EventSubscription:
            subscription = original_subscribe(session_id)
            if session_id is not None:
                monkeypatch.setattr(subscription._queue, "qsize", lambda: 1024)
            return subscription

        monkeypatch.setattr(event_bus, "subscribe", subscribe)
        parent = Agent(
            Session(work_dir=tmp_path), AgentProfile(llm_client=client, system_prompt=None, tools=[], attachments=[])
        )
        try:
            result = await asyncio.wait_for(
                _run_background_sub_agent(
                    facade,
                    launcher,
                    parent,
                    SubAgentState(sub_agent_type="finder", sub_agent_desc="overflow", sub_agent_prompt="report"),
                ),
                3,
            )
            assert not result.error and result.task_result == "final report"
            assert result.task_metadata is not None and result.task_metadata.usage is not None
            assert result.task_metadata.usage.total_cost == 0.25
            metadata = [item for item in parent.session.conversation_history if isinstance(item, TaskMetadataItem)]
            assert len(metadata) == 1 and len(metadata[0].sub_agent_task_metadata) == 1
        finally:
            await facade.stop()

    asyncio.run(test())


def test_sub_agent_launch_snapshot_preserves_identity_and_model_override(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home

    async def _test() -> None:
        parent_client = _RecordingClient("main-model", "main response")
        override_client = _ScriptedClient(
            "override-model-id",
            [
                [
                    message.AssistantTextDelta(content="override response", response_id="resp"),
                    message.AssistantMessage(
                        parts=message.text_parts_from_str("override response"), response_id="resp", stop_reason="stop"
                    ),
                ]
            ],
        )
        config = Config(
            main_model="main-model",
            provider_list=[
                ProviderConfig(
                    provider_name="test-provider",
                    protocol=llm_param.LLMClientProtocol.OPENAI,
                    api_key="test-key",
                    model_list=[ModelConfig(model_name="override-model", model_id="override-model-id")],
                )
            ],
        )
        event_bus, facade, launcher = _make_facade_launcher(
            monkeypatch,
            template_client=parent_client,
            config=config,
            override_client=override_client,
        )
        try:
            parent_session = Session(work_dir=tmp_path)
            parent_agent = Agent(
                session=parent_session,
                profile=AgentProfile(llm_client=parent_client, system_prompt=None, tools=[], attachments=[]),
            )

            state = SubAgentState(
                sub_agent_type="finder",
                sub_agent_desc="override test",
                sub_agent_prompt="hello",
                model="override-model",
                parent_tool_batch_id="launch-batch",
                parent_tool_batch_index=1,
                parent_tool_batch_size=2,
            )
            # Hold executable work until the real launcher publishes its initial snapshot.
            allow_start = asyncio.Event()
            submit = launcher._submit_operation

            async def delayed_submit(operation: op.Operation) -> str:
                await allow_start.wait()
                return await submit(operation)

            monkeypatch.setattr(launcher, "_submit_operation", delayed_submit)
            monkeypatch.setattr("klaude_code.tui.renderer.SPINNER_UPDATE_MIN_INTERVAL_S", 0)
            subscription = event_bus.subscribe(None)
            task = await launcher.start_sub_agent(parent_agent, state)
            initial = _drain_subscription_events(subscription)
            assert not any(isinstance(event, events.TaskStartEvent) for event in initial)
            snapshot_event = next(event for event in initial if isinstance(event, events.BackgroundTasksUpdatedEvent))
            assert snapshot_event.tasks[0].ref.session_id == task.ref.session_id
            status: list[tuple[PromptStatusLine, ...]] = []
            renderer = TUICommandRenderer(status_sink=lambda lines, _: status.append(lines))
            renderer.console = Console(file=io.StringIO(), theme=renderer.themes.app_theme, width=120)
            renderer.set_progress_ui_suspended(True)
            machine = DisplayStateMachine()
            await renderer.execute(machine.transition(events.TaskStartEvent(session_id=parent_session.id)))
            await renderer.execute(
                machine.transition(
                    events.ToolCallEvent(
                        session_id=parent_session.id,
                        tool_call_id="launch",
                        tool_name=tools.AGENT,
                        arguments=json.dumps({"type": state.sub_agent_type, "description": state.sub_agent_desc}),
                        tool_batch_id=state.parent_tool_batch_id,
                        tool_batch_index=state.parent_tool_batch_index,
                        tool_batch_size=state.parent_tool_batch_size,
                    )
                )
            )
            await renderer.execute(machine.transition(snapshot_event))
            assert task.ref.session_id is not None
            color = renderer._sessions[task.ref.session_id].color
            assert color == renderer.themes.sub_agent_styles[2]
            assert any("Initializing" in line.text for line in status[-1])
            allow_start.set()
            response = await facade.task_manager.manage(
                parent_session.id, tmp_path, TaskRequest(action="wait", task_id=task.ref.task_id)
            )
            child_events = [
                event
                for event in _drain_subscription_events(subscription)
                if isinstance(
                    event,
                    (
                        events.TaskStartEvent,
                        events.AssistantTextStartEvent,
                        events.AssistantTextDeltaEvent,
                        events.AssistantTextEndEvent,
                    ),
                )
            ]
            assert any(isinstance(event, events.TaskStartEvent) for event in child_events)
            assert any(isinstance(event, events.AssistantTextDeltaEvent) for event in child_events)
            for event in child_events:
                await renderer.execute(machine.transition(event))
                assert renderer._sessions[task.ref.session_id].color == color
            start = next(event for event in child_events if isinstance(event, events.TaskStartEvent))
            await renderer.execute(machine.transition(start))
            assert renderer._sessions[task.ref.session_id].color == color
            await renderer.stop()

            spawn_entries = [
                item for item in parent_session.conversation_history if isinstance(item, message.SpawnSubAgentEntry)
            ]
            assert response.output == "override response"
            assert response.tasks[0].result is not None and not response.tasks[0].result.error
            assert parent_client.call_count == 0
            assert override_client.call_count == 1
            assert spawn_entries[0].model == "override-model"
            snapshot = (await facade.task_manager.list_tasks(parent_session.id, tmp_path))[0]
            assert snapshot.parent_tool_batch_id == "launch-batch"
            assert snapshot.parent_tool_batch_index == 1
            assert snapshot.parent_tool_batch_size == 2
            restored = TaskManager(None, AsyncMock(), AsyncMock())
            persisted = (await restored.list_tasks(parent_session.id, tmp_path))[0]
            assert persisted.parent_tool_batch_id == snapshot.parent_tool_batch_id
            assert persisted.parent_tool_batch_index == snapshot.parent_tool_batch_index
            assert persisted.parent_tool_batch_size == snapshot.parent_tool_batch_size

            child_session = Session.load(task.ref.session_id, work_dir=tmp_path)
            assert child_session.parent_session_id == parent_session.id
            assert child_session.spawn_kind == "subagent"
            assert child_session.agent_type == "finder"
            assert child_session.model_config_name == "override-model"
        finally:
            await facade.stop()

    asyncio.run(_test())


def test_fork_context_model_override_updates_child_session_metadata(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home

    async def _test() -> None:
        parent_client = _RecordingClient("main-model", "main response")
        override_client = _RecordingClient("gpt-4.1", "override response")
        config = Config(
            main_model="main-model",
            provider_list=[
                ProviderConfig(
                    provider_name="test-provider",
                    protocol=llm_param.LLMClientProtocol.OPENAI,
                    api_key="test-key",
                    model_list=[ModelConfig(model_name="override-model", model_id="gpt-4.1")],
                )
            ],
        )
        _event_bus, facade, launcher = _make_facade_launcher(
            monkeypatch,
            template_client=parent_client,
            config=config,
            override_client=override_client,
        )
        try:
            parent_session = Session(work_dir=tmp_path)
            parent_session.model_name = "main-model"
            parent_session.prompt_cache_key = "parent-cache-lineage"
            parent_agent = Agent(
                session=parent_session,
                profile=AgentProfile(
                    llm_client=parent_client,
                    system_prompt="parent prompt",
                    tools=[],
                    attachments=[],
                ),
            )

            result = await _run_background_sub_agent(
                facade,
                launcher,
                parent_agent,
                SubAgentState(
                    sub_agent_type="general-purpose-fork-context",
                    sub_agent_desc="override test",
                    sub_agent_prompt="hello",
                    model="override-model",
                    fork_context=True,
                ),
            )

            child_session = Session.load(result.session_id, work_dir=tmp_path)
            child_tools = override_client.call_params[0].tools
            assert child_tools is not None
            child_tool_names = {schema.name for schema in child_tools}
            assert child_session.model_name == "gpt-4.1"
            assert child_session.model_config_name == "override-model"
            assert child_session.prompt_cache_key == "parent-cache-lineage"
            assert child_session.parent_session_id == parent_session.id
            assert override_client.call_params[0].prompt_cache_key == "parent-cache-lineage"
            assert tools.APPLY_PATCH in child_tool_names
            assert tools.EDIT not in child_tool_names
            assert tools.WRITE not in child_tool_names
        finally:
            await facade.stop()

    asyncio.run(_test())


def test_fork_context_file_change_summary_merges_child_delta_into_parent(
    tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    del isolated_home

    async def _test() -> None:
        parent_path = str(tmp_path / "parent.py")
        child_path = str(tmp_path / "child.txt")
        child_tool_call = message.AssistantMessage(
            parts=[
                message.ToolCallPart(
                    call_id="write-child",
                    tool_name=tools.WRITE,
                    arguments_json=json.dumps({"file_path": child_path, "content": "hello\nworld\n"}),
                )
            ],
            stop_reason="tool_use",
        )
        child_final = message.AssistantMessage(
            parts=[message.TextPart(text="child done")],
            stop_reason="stop",
            usage=Usage(input_tokens=10, output_tokens=5, input_cost=0.125),
        )
        parent_client = _ScriptedClient("main-model", [[child_tool_call], [child_final]])
        config = Config(main_model="main-model", provider_list=[])
        event_bus, facade, launcher = _make_facade_launcher(
            monkeypatch,
            template_client=parent_client,
            config=config,
        )
        try:
            parent_session = Session(work_dir=tmp_path)
            parent_session.file_change_summary.record_edited(parent_path)
            parent_session.file_change_summary.add_diff(added=5, removed=1, path=parent_path)
            parent_agent = Agent(
                session=parent_session,
                profile=AgentProfile(
                    llm_client=parent_client,
                    system_prompt="parent prompt",
                    tools=[WriteTool.schema()],
                    attachments=[],
                ),
            )
            subscription = event_bus.subscribe(None)

            result = await _run_background_sub_agent(
                facade,
                launcher,
                parent_agent,
                SubAgentState(
                    sub_agent_type="general-purpose-fork-context",
                    sub_agent_desc="write child",
                    sub_agent_prompt="write child file",
                    fork_context=True,
                ),
            )

            assert result.task_result == "child done"
            assert parent_client.call_count == 2
            assert Path(child_path).read_text(encoding="utf-8") == "hello\nworld\n"

            summary = parent_session.file_change_summary
            assert summary.file_diffs[parent_path].added == 5
            assert summary.file_diffs[parent_path].removed == 1
            assert summary.file_diffs[child_path].added == 2
            assert summary.file_diffs[child_path].removed == 0
            assert summary.diff_lines_added == 7
            assert summary.diff_lines_removed == 1
            assert summary.edited_files == [parent_path]
            assert summary.created_files == [child_path]
            await facade.task_manager.settle_agent_results(parent_session)
            await facade.task_manager.settle_agent_results(parent_session)
            accounting = [
                item
                for item in parent_session.conversation_history
                if isinstance(item, TaskMetadataItem) and item.background_task_id is not None
            ]
            assert len(accounting) == 1
            assert accounting[0].sub_agent_task_metadata[0].usage is not None
            assert accounting[0].sub_agent_task_metadata[0].usage.total_cost == 0.125
            restored_parent = Session.load(parent_session.id, work_dir=tmp_path)
            restored_manager = TaskManager(None, AsyncMock(), AsyncMock())
            await restored_manager.settle_agent_results(restored_parent)
            assert restored_parent.file_change_summary == summary
            stats = accumulate_session_usage(restored_parent)
            assert stats.total.total_cost == 0.125
            assert stats.task_count == 0
            replayed_accounting = [
                event
                for event in restored_parent.get_history_item()
                if isinstance(event, events.TaskMetadataEvent) and event.session_id == restored_parent.id
            ]
            assert len(replayed_accounting) == 1
            assert replayed_accounting[0].metadata.background_task_id == accounting[0].background_task_id
            assert not any(
                isinstance(event, events.TaskFinishEvent) and event.session_id == restored_parent.id
                for event in restored_parent.get_history_item()
            )
            assert (
                len(
                    [
                        item
                        for item in restored_parent.conversation_history
                        if isinstance(item, TaskMetadataItem) and item.background_task_id is not None
                    ]
                )
                == 1
            )

            emitted = _drain_subscription_events(subscription)
            child_summary_events = [event for event in emitted if isinstance(event, events.TaskFileChangeSummaryEvent)]
            assert len(child_summary_events) == 1
            assert child_summary_events[0].summary.files[0].path == child_path
            task_starts = [
                event
                for event in emitted
                if isinstance(event, events.TaskStartEvent) and event.session_id == result.session_id
            ]
            assert task_starts and task_starts[0].parent_session_id == parent_session.id
        finally:
            await facade.stop()

    asyncio.run(_test())


def test_fork_context_llm_fallback_preserves_current_profile(tmp_path: Path, isolated_home: Path) -> None:
    del isolated_home

    parent_client = _RecordingClient("main-model", "main response")
    replacement_client = _RecordingClient("fallback-model", "fallback response")
    profile_provider = _TestProfileProvider()
    session = Session(work_dir=tmp_path)
    session.sub_agent_state = SubAgentState(
        sub_agent_type="general-purpose-fork-context",
        sub_agent_desc="fork",
        sub_agent_prompt="prompt",
        fork_context=True,
    )
    agent = Agent(
        session=session,
        profile=AgentProfile(llm_client=parent_client, system_prompt="fork prompt", tools=[], attachments=[]),
        model_profile_provider=profile_provider,
    )

    profile = agent._apply_llm_client_change(replacement_client)  # pyright: ignore[reportPrivateUsage]

    assert profile.llm_client is replacement_client
    assert profile.system_prompt == "fork prompt"
    assert profile.tools == []
    assert profile_provider.model_names == []


def test_sub_agent_tool_cancellation_propagates_cancelled_error() -> None:
    async def _test() -> None:
        started_event = asyncio.Event()
        _SlowSubAgentTool.started = started_event

        executor = ToolExecutor(
            context=_tool_context(),
            registry={"Finder": _SlowSubAgentTool},
            append_history=lambda items: None,  # type: ignore[arg-type]
        )

        tool_call = ToolCallRequest(
            response_id="resp1",
            call_id="tc1",
            tool_name="Finder",
            arguments_json="{}",
        )

        task = _consume_tool_executor(executor, [tool_call])

        # Wait until the fake sub-agent tool call has started so we know the
        # executor is blocked inside run_tools on the sub-agent task.
        await asyncio.wait_for(started_event.wait(), timeout=1.0)
        assert not task.done()

        # Cancelling the outer task should propagate asyncio.CancelledError all
        # the way out instead of being swallowed inside ToolExecutor.
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(_test())


def test_agent_tool_concurrent_sub_agents_share_responses_client_safely() -> None:
    async def _test() -> None:
        release = asyncio.Event()
        started_one = asyncio.Event()
        started_two = asyncio.Event()
        stream_one = _BlockingFakeStream("resp_1", "subagent one", started_one, release)
        stream_two = _BlockingFakeStream("resp_2", "subagent two", started_two, release)
        streams = iter([stream_one, stream_two])

        mock_call = AsyncMock(side_effect=lambda param: next(streams))  # pyright: ignore[reportUnknownLambdaType]

        async def _run_subtask(
            state: Any,
            record_session_id: Any,
        ) -> SubAgentResult:
            if callable(record_session_id):
                record_session_id(f"session-{state.sub_agent_desc}")

            stream = await mock_call(
                llm_param.LLMCallParameter(
                    input=[message.UserMessage(parts=[message.TextPart(text=state.sub_agent_prompt)])],
                    model_id="gpt-5.4",
                    session_id=f"call-{state.sub_agent_desc}",
                    tools=[],
                )
            )

            final_message: message.AssistantMessage | None = None
            async for item in stream:
                if isinstance(item, message.AssistantMessage):
                    final_message = item

            assert final_message is not None
            return SubAgentResult(
                task_result=message.join_text_parts(final_message.parts),
                session_id=f"session-{state.sub_agent_desc}",
            )

        todo_context = TodoContext(get_todos=lambda: [], set_todos=lambda todos: None)
        context = ToolContext(
            file_tracker={},
            todo_context=todo_context,
            session_id="test",
            work_dir=Path("/tmp"),
            run_subtask=_run_subtask,
        )
        history: list[message.HistoryEvent] = []
        executor = ToolExecutor(context=context, registry={tools.AGENT: AgentTool}, append_history=history.extend)

        tool_calls = [
            ToolCallRequest(
                response_id="resp-parent",
                call_id="call-1",
                tool_name=tools.AGENT,
                arguments_json='{"type":"finder","description":"one","prompt":"first"}',
            ),
            ToolCallRequest(
                response_id="resp-parent",
                call_id="call-2",
                tool_name=tools.AGENT,
                arguments_json='{"type":"general-purpose","description":"two","prompt":"second"}',
            ),
        ]

        async def _collect_events() -> list[object]:
            return [event async for event in executor.run_tools(tool_calls)]

        events_task = asyncio.create_task(_collect_events())
        await asyncio.wait_for(asyncio.gather(started_one.wait(), started_two.wait()), timeout=1)
        release.set()

        events = await events_task
        results = [event for event in events if isinstance(event, ToolExecutionResult)]
        session_ids = {
            ui_extra.session_id
            for result in results
            if isinstance((ui_extra := result.tool_result.ui_extra), SessionIdUIExtra)
        }

        assert len(results) == 2
        assert {result.tool_result.output_text for result in results} == {"subagent one", "subagent two"}
        assert session_ids == {"session-one", "session-two"}
        assert mock_call.call_count == 2

    asyncio.run(_test())
