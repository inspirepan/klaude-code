# pyright: reportPrivateUsage=false
from __future__ import annotations

import asyncio
import json
import os
import shutil
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import klaude_code.tool.core.runner as runner
from klaude_code.protocol import llm_param, message, tools
from klaude_code.protocol.models import (
    BashUIExtra,
    SessionIdUIExtra,
    TaskMetadata,
    TodoItem,
    TodoListUIExtra,
    TodoUIExtra,
    ToolSideEffect,
    Usage,
)
from klaude_code.tool.core.abc import ToolABC, ToolConcurrencyPolicy, ToolMetadata
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.core.runner import (
    ToolCallRequest,
    ToolExecutionCallStarted,
    ToolExecutionLongRunning,
    ToolExecutionOutputDelta,
    ToolExecutionResult,
    ToolExecutionTodoChange,
    ToolExecutor,
    ToolExecutorEvent,
    _invoke_tool,
)
from klaude_code.tool.file.read_tool import ReadTool
from klaude_code.tool.shell.bash_tool import BashTool
from tests.agent.agent_harness import create_harness


def _tool_context() -> ToolContext:
    todo_context = TodoContext(get_todos=lambda: [], set_todos=lambda todos: None)
    return ToolContext(file_tracker={}, todo_context=todo_context, session_id="test", work_dir=Path("/tmp"))


def arun(coro: Any) -> Any:
    """Helper to run async coroutines."""
    return asyncio.run(coro)


class MockSuccessTool(ToolABC):
    """Mock tool that succeeds."""

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockSuccess",
            type="function",
            description="Mock success tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        del context
        return message.ToolResultMessage(status="success", output_text="Success!")


class MockErrorTool(ToolABC):
    """Mock tool that raises an exception."""

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockError",
            type="function",
            description="Mock error tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        del context
        raise ValueError("Something went wrong")


class MockTodoChangeTool(ToolABC):
    """Mock tool that triggers todo change side effect."""

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockTodoChange",
            type="function",
            description="Mock todo change tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        del context
        todos = [TodoItem(content="Test todo", status="pending")]
        ui_extra = TodoListUIExtra(todo_list=TodoUIExtra(todos=todos, new_completed=[]))
        return message.ToolResultMessage(
            status="success",
            output_text="Todo updated",
            ui_extra=ui_extra,
            side_effects=[ToolSideEffect.TODO_CHANGE],
        )


class MockConcurrentTool(ToolABC):
    """Mock tool marked as concurrent."""

    @classmethod
    def metadata(cls) -> ToolMetadata:
        return ToolMetadata(concurrency_policy=ToolConcurrencyPolicy.CONCURRENT)

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockConcurrent",
            type="function",
            description="Mock concurrent tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        del context
        return message.ToolResultMessage(status="success", output_text="Concurrent!")


class MockSlowConcurrentTool(ToolABC):
    """Mock concurrent tool that waits before returning."""

    @classmethod
    def metadata(cls) -> ToolMetadata:
        return ToolMetadata(concurrency_policy=ToolConcurrencyPolicy.CONCURRENT)

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockSlowConcurrent",
            type="function",
            description="Mock slow concurrent tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        del context
        await asyncio.sleep(0.2)
        return message.ToolResultMessage(status="success", output_text="Slow concurrent!")


class MockStreamingTool(ToolABC):
    """Mock tool that emits incremental output."""

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockStreaming",
            type="function",
            description="Mock streaming tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        if context.emit_tool_output_delta is not None:
            await context.emit_tool_output_delta("alpha")
            await context.emit_tool_output_delta("beta")
        return message.ToolResultMessage(status="success", output_text="alphabeta")


class MockSlowStreamingTool(ToolABC):
    """Mock tool that emits one chunk, waits, then returns."""

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name="MockSlowStreaming",
            type="function",
            description="Mock slow streaming tool",
            parameters={"type": "object", "properties": {}},
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        del arguments
        if context.emit_tool_output_delta is not None:
            await context.emit_tool_output_delta("first")
        await asyncio.sleep(0.2)
        return message.ToolResultMessage(status="success", output_text="done")


def test_agent_calls_receive_stable_batch_context() -> None:
    seen: list[tuple[str | None, int | None, int | None]] = []

    class CaptureAgentTool(ToolABC):
        @classmethod
        def metadata(cls) -> ToolMetadata:
            return ToolMetadata(concurrency_policy=ToolConcurrencyPolicy.CONCURRENT)

        @classmethod
        def schema(cls) -> llm_param.ToolSchema:
            return llm_param.ToolSchema(
                name=tools.AGENT,
                type="function",
                description="capture batch context",
                parameters={"type": "object", "properties": {}},
            )

        @classmethod
        async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
            del arguments
            seen.append(
                (
                    context.tool_batch_id,
                    context.tool_batch_index,
                    context.tool_batch_size,
                )
            )
            return message.ToolResultMessage(status="success", output_text="done")

    async def _test() -> None:
        executor = ToolExecutor(
            context=_tool_context(),
            registry={tools.AGENT: CaptureAgentTool},
            append_history=lambda items: None,
        )
        calls = [
            ToolCallRequest(response_id="response-1", call_id="agent-a", tool_name=tools.AGENT, arguments_json="{}"),
            ToolCallRequest(response_id="response-1", call_id="agent-b", tool_name=tools.AGENT, arguments_json="{}"),
        ]
        started = [event async for event in executor.run_tools(calls) if isinstance(event, ToolExecutionCallStarted)]
        assert [(event.tool_batch_id, event.tool_batch_index, event.tool_batch_size) for event in started] == [
            ("response-1", 0, 2),
            ("response-1", 1, 2),
        ]

    arun(_test())
    assert sorted(seen) == [
        ("response-1", 0, 2),
        ("response-1", 1, 2),
    ]


class TestRunTool:
    """Test run_tool function."""

    @pytest.fixture
    def registry(self) -> dict[str, type[ToolABC]]:
        return {
            "MockSuccess": MockSuccessTool,
            "MockError": MockErrorTool,
            "MockTodoChange": MockTodoChangeTool,
        }

    def test_successful_tool_call(self, registry: dict[str, type[ToolABC]]):
        """Test successful tool execution."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockSuccess",
            arguments_json="{}",
        )
        result = arun(_invoke_tool(tool_call, registry, _tool_context()))

        assert result.status == "success"
        assert result.output_text == "Success!"
        assert result.call_id == "test_123"
        assert result.tool_name == "MockSuccess"

    def test_tool_not_found(self, registry: dict[str, type[ToolABC]]):
        """Test calling non-existent tool."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="NonExistent",
            arguments_json="{}",
        )
        result = arun(_invoke_tool(tool_call, registry, _tool_context()))

        assert result.status == "error"
        assert result.output_text is not None and "not exists" in result.output_text
        assert result.tool_name == "NonExistent"

    def test_tool_exception_handling(self, registry: dict[str, type[ToolABC]]):
        """Test tool that raises exception."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockError",
            arguments_json="{}",
        )
        result = arun(_invoke_tool(tool_call, registry, _tool_context()))

        assert result.status == "error"
        assert result.output_text is not None and "ValueError" in result.output_text
        assert "Something went wrong" in result.output_text


class TestToolExecutor:
    """Test ToolExecutor class."""

    @pytest.fixture
    def registry(self) -> dict[str, type[ToolABC]]:
        return {
            "MockSuccess": MockSuccessTool,
            "MockTodoChange": MockTodoChangeTool,
            "MockStreaming": MockStreamingTool,
            "MockSlowStreaming": MockSlowStreamingTool,
            "MockSlowConcurrent": MockSlowConcurrentTool,
        }

    @pytest.fixture
    def history(self) -> list[message.HistoryEvent]:
        return []

    @pytest.fixture
    def executor(self, registry: dict[str, type[ToolABC]], history: list[message.HistoryEvent]) -> ToolExecutor:
        def append_history(items: Sequence[message.HistoryEvent]) -> None:
            history.extend(items)

        return ToolExecutor(context=_tool_context(), registry=registry, append_history=append_history)

    def test_run_single_tool(self, executor: ToolExecutor):
        """Test running a single tool call."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockSuccess",
            arguments_json="{}",
        )

        async def collect_events() -> list[ToolExecutorEvent]:
            events: list[ToolExecutorEvent] = []
            async for event in executor.run_tools([tool_call]):
                events.append(event)
            return events

        events = arun(collect_events())

        # Should have call started and result events
        assert len(events) == 2
        assert isinstance(events[0], ToolExecutionCallStarted)
        assert isinstance(events[1], ToolExecutionResult)

    def test_run_streaming_tool(self, executor: ToolExecutor) -> None:
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="stream_123",
            tool_name="MockStreaming",
            arguments_json="{}",
        )

        async def collect_events() -> list[ToolExecutorEvent]:
            events: list[ToolExecutorEvent] = []
            async for event in executor.run_tools([tool_call]):
                events.append(event)
            return events

        events = arun(collect_events())

        assert isinstance(events[0], ToolExecutionCallStarted)
        assert isinstance(events[1], ToolExecutionOutputDelta)
        assert events[1].content == "alpha"
        assert isinstance(events[2], ToolExecutionOutputDelta)
        assert events[2].content == "beta"
        assert isinstance(events[3], ToolExecutionResult)
        assert events[3].tool_result.output_text == "alphabeta"

    def test_run_streaming_tool_emits_delta_before_completion(self, executor: ToolExecutor) -> None:
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="slow_stream_123",
            tool_name="MockSlowStreaming",
            arguments_json="{}",
        )

        async def collect_first_event_before_completion() -> tuple[ToolExecutionOutputDelta, list[ToolExecutorEvent]]:
            seen: list[ToolExecutorEvent] = []
            stream = executor.run_tools([tool_call])

            first = await anext(stream)
            seen.append(first)
            second = await asyncio.wait_for(anext(stream), timeout=0.1)
            seen.append(second)

            rest: list[ToolExecutorEvent] = []
            async for event in stream:
                rest.append(event)
            assert isinstance(second, ToolExecutionOutputDelta)
            return second, [*seen, *rest]

        first_delta, events = arun(collect_first_event_before_completion())

        assert isinstance(first_delta, ToolExecutionOutputDelta)
        assert first_delta.content == "first"
        assert isinstance(events[-1], ToolExecutionResult)

    def test_run_tool_emits_long_running_event(self, executor: ToolExecutor, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(runner, "LONG_RUNNING_TOOL_THRESHOLD_SECONDS", 0.01)
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="slow_stream_123",
            tool_name="MockSlowStreaming",
            arguments_json="{}",
        )

        async def collect_events() -> list[ToolExecutorEvent]:
            return [event async for event in executor.run_tools([tool_call])]

        events = arun(collect_events())

        long_running_events = [e for e in events if isinstance(e, ToolExecutionLongRunning)]
        assert len(long_running_events) == 1
        assert long_running_events[0].tool_call is tool_call
        assert long_running_events[0].elapsed_seconds >= 0.01
        assert isinstance(events[-1], ToolExecutionResult)

    def test_concurrent_tool_emits_long_running_event_before_result(
        self, executor: ToolExecutor, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(runner, "LONG_RUNNING_TOOL_THRESHOLD_SECONDS", 0.01)
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="slow_concurrent_123",
            tool_name="MockSlowConcurrent",
            arguments_json="{}",
        )

        async def collect_events() -> list[ToolExecutorEvent]:
            return [event async for event in executor.run_tools([tool_call])]

        events = arun(collect_events())

        long_running_index = next(i for i, event in enumerate(events) if isinstance(event, ToolExecutionLongRunning))
        result_index = next(i for i, event in enumerate(events) if isinstance(event, ToolExecutionResult))
        assert long_running_index < result_index

    def test_agent_tool_does_not_emit_long_running_event(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(runner, "LONG_RUNNING_TOOL_THRESHOLD_SECONDS", 0.01)
        history: list[message.HistoryEvent] = []
        executor = ToolExecutor(
            context=_tool_context(),
            registry={tools.AGENT: MockSlowConcurrentTool},
            append_history=history.extend,
        )
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="agent_123",
            tool_name=tools.AGENT,
            arguments_json="{}",
        )

        async def collect_events() -> list[ToolExecutorEvent]:
            return [event async for event in executor.run_tools([tool_call])]

        events = arun(collect_events())

        assert not any(isinstance(event, ToolExecutionLongRunning) for event in events)
        assert any(isinstance(event, ToolExecutionResult) for event in events)

    def test_run_multiple_tools_sequentially(self, executor: ToolExecutor):
        """Test running multiple regular tools sequentially."""
        tool_calls = [
            ToolCallRequest(response_id=None, call_id="test_1", tool_name="MockSuccess", arguments_json="{}"),
            ToolCallRequest(response_id=None, call_id="test_2", tool_name="MockSuccess", arguments_json="{}"),
        ]

        async def collect_events() -> list[ToolExecutorEvent]:
            events: list[ToolExecutorEvent] = []
            async for event in executor.run_tools(tool_calls):
                events.append(event)
            return events

        events = arun(collect_events())

        # Each tool should have call started + result
        assert len(events) == 4
        call_started_events = [e for e in events if isinstance(e, ToolExecutionCallStarted)]
        result_events = [e for e in events if isinstance(e, ToolExecutionResult)]
        assert len(call_started_events) == 2
        assert len(result_events) == 2

    def test_todo_change_side_effect(self, executor: ToolExecutor):
        """Test tool emitting todo change side effect."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockTodoChange",
            arguments_json="{}",
        )

        async def collect_events() -> list[ToolExecutorEvent]:
            events: list[ToolExecutorEvent] = []
            async for event in executor.run_tools([tool_call]):
                events.append(event)
            return events

        events = arun(collect_events())

        # Should have call started, result, and todo change events
        todo_events = [e for e in events if isinstance(e, ToolExecutionTodoChange)]
        assert len(todo_events) == 1
        assert len(todo_events[0].todos) == 1
        assert todo_events[0].todos[0].content == "Test todo"

    def test_cancel_unfinished_tools(self, executor: ToolExecutor):
        """Test cancelling unfinished tool calls."""
        # Manually add unfinished calls
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockSuccess",
            arguments_json="{}",
        )
        executor._unfinished_calls["test_123"] = tool_call

        events = list(executor.on_interrupt())

        # Should have call started and result (aborted) events
        assert len(events) == 2
        assert isinstance(events[0], ToolExecutionCallStarted)
        assert isinstance(events[1], ToolExecutionResult)
        assert events[1].tool_result.status == "aborted"

    def test_cancel_includes_session_id_ui_extra_when_available(self, executor: ToolExecutor):
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockSuccess",
            arguments_json="{}",
        )
        executor._unfinished_calls["test_123"] = tool_call
        executor._sub_agent_session_ids["test_123"] = "session_abc"  # pyright: ignore[reportPrivateUsage]

        events = list(executor.on_interrupt())

        assert len(events) == 2
        assert isinstance(events[1], ToolExecutionResult)
        assert isinstance(events[1].tool_result.ui_extra, SessionIdUIExtra)
        assert events[1].tool_result.ui_extra.session_id == "session_abc"

    def test_cancel_uses_registered_interrupt_result(self, executor: ToolExecutor, history: list[message.HistoryEvent]):
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name=tools.BASH,
            arguments_json="{}",
        )
        executor._unfinished_calls["test_123"] = tool_call
        executor._tool_interrupt_result_getters["test_123"] = lambda: message.ToolResultMessage(
            status="aborted",
            output_text="Interrupted by user after 0.12 seconds running: sleep 10",
        )

        events = list(executor.on_interrupt())

        assert len(events) == 2
        assert isinstance(events[1], ToolExecutionResult)
        assert events[1].tool_result.status == "aborted"
        assert events[1].tool_result.call_id == "test_123"
        assert events[1].tool_result.tool_name == tools.BASH
        assert events[1].tool_result.output_text == "Interrupted by user after 0.12 seconds running: sleep 10"
        assert history[-1] == events[1].tool_result

    def test_cancel_preserves_metadata_from_interrupt_result(self, executor: ToolExecutor):
        """The generic interrupt result owns any partial metadata."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockSuccess",
            arguments_json="{}",
        )
        executor._unfinished_calls["test_123"] = tool_call
        executor._tool_interrupt_result_getters["test_123"] = lambda: message.ToolResultMessage(
            status="aborted",
            output_text="interrupted",
            task_metadata=TaskMetadata(
                model_name="test-model",
                usage=Usage(input_tokens=100, output_tokens=50),
                description="Test sub-agent",
            ),
        )

        events = list(executor.on_interrupt())

        assert len(events) == 2
        assert isinstance(events[1], ToolExecutionResult)
        assert events[1].tool_result.task_metadata is not None
        assert events[1].tool_result.task_metadata.model_name == "test-model"
        assert events[1].tool_result.task_metadata.description == "Test sub-agent"
        assert events[1].tool_result.task_metadata.usage is not None
        assert events[1].tool_result.task_metadata.usage.input_tokens == 100

    def test_cancel_already_emitted_call(self, executor: ToolExecutor):
        """Test cancelling call that was already emitted."""
        tool_call = ToolCallRequest(
            response_id=None,
            call_id="test_123",
            tool_name="MockSuccess",
            arguments_json="{}",
        )
        executor._unfinished_calls["test_123"] = tool_call
        executor._call_event_emitted.add("test_123")

        events = list(executor.on_interrupt())

        # Should only have result event (call started was already emitted)
        assert len(events) == 1
        assert isinstance(events[0], ToolExecutionResult)

    def test_cancel_with_no_unfinished(self, executor: ToolExecutor):
        """Test cancel with no unfinished calls."""
        events = list(executor.on_interrupt())
        assert events == []


def test_mixed_tool_batch_preserves_emission_order() -> None:
    async def run() -> None:
        timeline: list[str] = []
        history: list[message.HistoryEvent] = []
        trailing_finished = asyncio.Event()

        class AgentTool(MockConcurrentTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                name = json.loads(arguments)["name"]
                timeline.append(f"start {name}")
                if name == "agent-b":
                    await trailing_finished.wait()
                timeline.append(f"finish {name}")
                if name == "agent-c":
                    trailing_finished.set()
                return message.ToolResultMessage(status="success", output_text=name)

        class ShellTool(MockSuccessTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                timeline.append("start bash")
                await asyncio.sleep(0)
                timeline.append("finish bash")
                return message.ToolResultMessage(status="success", output_text="bash")

        executor = ToolExecutor(
            context=_tool_context(),
            registry={tools.AGENT: AgentTool, tools.BASH: ShellTool},
            append_history=history.extend,
        )
        names = ["agent-a", "bash", "agent-b", "agent-c"]
        calls = [
            ToolCallRequest(None, name, tools.BASH if name == "bash" else tools.AGENT, json.dumps({"name": name}))
            for name in names
        ]
        async with asyncio.timeout(3):
            observed = [event async for event in executor.run_tools(calls)]

        assert timeline[:4] == ["start agent-a", "finish agent-a", "start bash", "finish bash"]
        assert timeline[4:] == ["start agent-b", "start agent-c", "finish agent-c", "finish agent-b"]
        assert [event.tool_call.call_id for event in observed if isinstance(event, ToolExecutionCallStarted)] == names
        results = [event for event in observed if isinstance(event, ToolExecutionResult)]
        assert [event.tool_result.output_text for event in results] == names
        assert [event.is_last_in_step for event in results] == [False, False, False, True]
        assert history == [event.tool_result for event in results]

    arun(run())


def test_interrupted_parallel_batch_keeps_completed_results_in_emission_order() -> None:
    async def run() -> None:
        history: list[message.HistoryEvent] = []
        slow_cancelled = asyncio.Event()

        class SlowAgent(MockConcurrentTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                try:
                    await asyncio.Event().wait()
                finally:
                    slow_cancelled.set()
                raise AssertionError("unreachable")

        class UnstartedBash(MockSuccessTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                pytest.fail("interrupted serial group started")

        fast_tool = tools.WEB_FETCH
        executor = ToolExecutor(
            context=_tool_context(),
            registry={tools.AGENT: SlowAgent, fast_tool: MockConcurrentTool, tools.BASH: UnstartedBash},
            append_history=history.extend,
        )
        calls = [ToolCallRequest(None, name, name, "{}") for name in [tools.AGENT, fast_tool, tools.BASH]]

        async def consume() -> list[ToolExecutorEvent]:
            return [event async for event in executor.run_tools(calls)]

        consumer = asyncio.create_task(consume())
        try:
            async with asyncio.timeout(3):
                while fast_tool not in executor._completed_calls:
                    await asyncio.sleep(0)
                interrupted = list(executor.on_interrupt())
                await slow_cancelled.wait()
            results = [event.tool_result for event in interrupted if isinstance(event, ToolExecutionResult)]
            assert [result.call_id for result in results] == [tools.AGENT, fast_tool, tools.BASH]
            assert [result.status for result in results] == ["aborted", "success", "aborted"]
            assert history == results
        finally:
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)

    arun(run())


@pytest.mark.parametrize("read_name", [tools.READ, tools.LOOK_AT])
@pytest.mark.parametrize("intervening_tool", [None, tools.EDIT, tools.BASH, tools.MANAGE_TASKS])
def test_read_repeat_blocks_only_until_other_tool_runs(read_name: str, intervening_tool: str | None) -> None:
    async def run() -> None:
        ran: list[str] = []

        class ReadTool(MockConcurrentTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                ran.append(arguments)
                return message.ToolResultMessage(status="success", output_text="same contents")

        history: list[message.HistoryEvent] = []
        executor = ToolExecutor(
            context=_tool_context(),
            registry={
                read_name: ReadTool,
                tools.EDIT: MockSuccessTool,
                tools.BASH: MockSuccessTool,
                tools.MANAGE_TASKS: MockSuccessTool,
            },
            append_history=history.extend,
        )
        first = '{"file_path":"a","limit":2}'
        second = '{ "limit": 2, "file_path": "a" }'
        calls = [ToolCallRequest(None, str(i), read_name, args) for i, args in enumerate([first, second])]
        if intervening_tool is not None:
            calls.extend(ToolCallRequest(None, f"other-{i}", intervening_tool, "{}") for i in range(3))
        calls.append(ToolCallRequest(None, "third", read_name, first))
        results = [
            event.tool_result async for event in executor.run_tools(calls) if isinstance(event, ToolExecutionResult)
        ]
        if intervening_tool is None:
            assert [result.status for result in results] == ["success", "success", "error"]
            assert "already in context" in results[-1].output_text
            assert "change" in results[-1].output_text
            assert ran == [first, second]
        else:
            assert [result.status for result in results] == ["success"] * 6
            assert ran == [first, second, first]
        assert history == results

    arun(run())


@pytest.mark.parametrize("change_status", [False, True])
def test_new_read_result_restarts_count_before_offloading(change_status: bool) -> None:
    async def run() -> None:
        large = "x" * 50_000
        responses = iter(
            [
                message.ToolResultMessage(status="success", output_text=large),
                message.ToolResultMessage(
                    status="error" if change_status else "success",
                    output_text=large if change_status else large + "changed",
                ),
                message.ToolResultMessage(
                    status="error" if change_status else "success",
                    output_text=large if change_status else large + "changed",
                ),
            ]
        )

        class LookAtTool(MockConcurrentTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                return next(responses)

        executor = ToolExecutor(
            context=_tool_context(),
            registry={tools.LOOK_AT: LookAtTool},
            append_history=lambda _: None,
        )
        calls = [ToolCallRequest(None, str(i), tools.LOOK_AT, "{}") for i in range(4)]
        results = [
            event.tool_result async for event in executor.run_tools(calls) if isinstance(event, ToolExecutionResult)
        ]
        assert "Full output saved to:" in results[2].output_text
        assert results[3].status == "error"
        assert "already in context" in results[3].output_text

    arun(run())


@pytest.mark.parametrize("read_name", [tools.READ, tools.LOOK_AT])
def test_read_repeat_resets_when_file_changes_externally(tmp_path: Path, read_name: str) -> None:
    async def run() -> None:
        path = tmp_path / "target"
        path.write_text("original")
        arguments = json.dumps({"file_path": str(path)})

        class ReadFile(MockConcurrentTool):
            @classmethod
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                try:
                    return message.ToolResultMessage(status="success", output_text=path.read_text())
                except FileNotFoundError:
                    return message.ToolResultMessage(status="error", output_text="missing")

        executor = ToolExecutor(context=_tool_context(), registry={read_name: ReadFile}, append_history=lambda _: None)

        async def read(call_id: str) -> str:
            (result,) = [
                event.tool_result
                async for event in executor.run_tools([ToolCallRequest(None, call_id, read_name, arguments)])
                if isinstance(event, ToolExecutionResult)
            ]
            return result.output_text

        assert await read("first") == await read("second") == "original"
        assert "already in context" in await read("blocked")
        path.write_text("changed externally")
        assert await read("changed") == await read("again") == "changed externally"
        path.unlink()
        assert await read("missing-first") == await read("missing-again") == "missing"
        path.write_text("reappeared")
        assert await read("reappeared") == "reappeared"

    arun(run())


def test_read_repeat_is_detected_across_model_steps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> None:
        target = tmp_path / "target.txt"
        target.write_text("first line\nsecond line\nthird line\n")
        arguments = json.dumps({"file_path": str(target), "limit": 2})
        harness = await create_harness(work_dir=tmp_path, tools={tools.READ: ReadTool}, monkeypatch=monkeypatch)
        for i in range(3):
            harness.fake_llm.enqueue(
                message.AssistantMessage(
                    parts=[message.ToolCallPart(call_id=f"read-{i}", tool_name=tools.READ, arguments_json=arguments)],
                    stop_reason="tool_use",
                )
            )
        harness.fake_llm.enqueue(message.AssistantMessage(parts=[message.TextPart(text="done")], stop_reason="stop"))

        await harness.run_task()
        results = [item for item in harness.get_history_messages() if isinstance(item, message.ToolResultMessage)]
        assert [item.call_id for item in results] == ["read-0", "read-1", "read-2"]
        assert [item.status for item in results] == ["success", "success", "error"]
        assert results[0].output_text == results[1].output_text
        assert "offset" in results[-1].output_text

    arun(run())


class TestToolExecutorEvents:
    """Test ToolExecutor event dataclasses."""

    def test_tool_execution_call_started(self):
        """Test ToolExecutionCallStarted dataclass."""
        tool_call = ToolCallRequest(response_id=None, call_id="123", tool_name="Test", arguments_json="{}")
        event = ToolExecutionCallStarted(tool_call=tool_call)
        assert event.tool_call.call_id == "123"
        assert event.tool_call.tool_name == "Test"

    def test_tool_execution_result(self):
        """Test ToolExecutionResult dataclass."""
        tool_call = ToolCallRequest(response_id=None, call_id="123", tool_name="Test", arguments_json="{}")
        tool_result = message.ToolResultMessage(status="success", output_text="Done")
        event = ToolExecutionResult(tool_call=tool_call, tool_result=tool_result)
        assert event.tool_call.call_id == "123"
        assert event.tool_result.status == "success"

    def test_tool_execution_todo_change(self):
        """Test ToolExecutionTodoChange dataclass."""
        todos = [
            TodoItem(content="Task 1", status="pending"),
            TodoItem(content="Task 2", status="completed"),
        ]
        event = ToolExecutionTodoChange(todos=todos)
        assert len(event.todos) == 2
        assert event.todos[0].content == "Task 1"


class TestBuildToolSideEffectEvents:
    """Test ToolExecutor._build_tool_side_effect_events method."""

    @pytest.fixture
    def executor(self) -> ToolExecutor:
        return ToolExecutor(
            context=_tool_context(),
            registry={},
            append_history=lambda x: None,
        )

    def test_no_side_effects(self, executor: ToolExecutor):
        """Test result with no side effects."""
        result = message.ToolResultMessage(status="success", output_text="Done")
        events = executor._build_tool_side_effect_events(result)
        assert events == []

    def test_todo_change_side_effect(self, executor: ToolExecutor):
        """Test todo change side effect generates event."""
        todos = [TodoItem(content="Task", status="pending")]
        ui_extra = TodoListUIExtra(todo_list=TodoUIExtra(todos=todos, new_completed=[]))
        result = message.ToolResultMessage(
            status="success",
            output_text="Done",
            ui_extra=ui_extra,
            side_effects=[ToolSideEffect.TODO_CHANGE],
        )
        events = executor._build_tool_side_effect_events(result)

        assert len(events) == 1
        assert isinstance(events[0], ToolExecutionTodoChange)
        assert events[0].todos[0].content == "Task"

    def test_todo_change_without_ui_extra(self, executor: ToolExecutor):
        """Test todo change side effect without proper ui_extra is ignored."""
        result = message.ToolResultMessage(
            status="success",
            output_text="Done",
            side_effects=[ToolSideEffect.TODO_CHANGE],
        )
        events = executor._build_tool_side_effect_events(result)
        assert events == []


class TestBashToolCancellation:
    def test_bash_tool_cancel_returns_partial_output(self) -> None:
        if os.name != "posix" or shutil.which("bash") is None:
            pytest.skip("bash tool requires POSIX + bash")

        async def _run() -> None:
            stdout_seen = asyncio.Event()

            async def _emit(content: str) -> None:
                if "partial_before_interrupt" in content:
                    stdout_seen.set()

            args = BashTool.BashArguments(command="echo partial_before_interrupt; sleep 10", timeout_ms=60_000)
            task = asyncio.create_task(
                BashTool.call_with_args(args, replace(_tool_context(), emit_tool_output_delta=_emit))
            )
            await asyncio.wait_for(stdout_seen.wait(), timeout=2.0)
            task.cancel()
            result = await task
            assert result.status == "aborted"
            assert "Interrupted by user after " in result.output_text
            assert " seconds running: echo partial_before_interrupt; sleep 10" in result.output_text
            assert "[stdout before interrupt]" in result.output_text
            assert "partial_before_interrupt" in result.output_text

        arun(_run())


class TestBashToolStreaming:
    def test_bash_tool_sets_python_unbuffered(self) -> None:
        if os.name != "posix" or shutil.which("bash") is None:
            pytest.skip("bash tool requires POSIX + bash")

        async def _run() -> None:
            args = BashTool.BashArguments(
                command="python -c 'import os; print(os.getenv(\"PYTHONUNBUFFERED\"))'", timeout_ms=5_000
            )
            result = await BashTool.call_with_args(args, _tool_context())
            assert result.output_text == "1"
            assert result.ui_extra == BashUIExtra(exit_code=0)

        arun(_run())

    def test_bash_command_emits_output_delta_immediately(self) -> None:
        if os.name != "posix" or shutil.which("bash") is None:
            pytest.skip("bash tool requires POSIX + bash")

        emitted: list[str] = []

        async def _emit(content: str) -> None:
            emitted.append(content)

        async def _run() -> None:
            args = BashTool.BashArguments(command="echo short; sleep 0.1; echo done", timeout_ms=5_000)
            result = await BashTool.call_with_args(args, replace(_tool_context(), emit_tool_output_delta=_emit))
            assert result.output_text == "short\ndone"

        arun(_run())

        assert emitted
        assert "".join(emitted) == "short\ndone\n"

    def test_bash_nonzero_exit_exposes_ui_exit_code(self) -> None:
        if os.name != "posix" or shutil.which("bash") is None:
            pytest.skip("bash tool requires POSIX + bash")

        async def _run() -> None:
            args = BashTool.BashArguments(command="printf failed; exit 7", timeout_ms=5_000)
            result = await BashTool.call_with_args(args, _tool_context())
            assert result.status == "success"
            assert result.ui_extra == BashUIExtra(exit_code=7)

        arun(_run())

    def test_bash_timeout_preserves_partial_output(self) -> None:
        if os.name != "posix" or shutil.which("bash") is None:
            pytest.skip("bash tool requires POSIX + bash")

        async def _run() -> None:
            # Print something, then sleep longer than the timeout.
            args = BashTool.BashArguments(
                command="echo partial_before_timeout; sleep 30",
                timeout_ms=500,
            )
            result = await BashTool.call_with_args(args, _tool_context())
            assert result.status == "error"
            assert "Timeout after 500 ms" in result.output_text
            assert "partial_before_timeout" in result.output_text

        arun(_run())
