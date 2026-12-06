import asyncio
import json
import time
from collections.abc import AsyncGenerator, Callable, Iterable, Iterator, Sequence
from contextlib import aclosing, suppress
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from klaude_code.prompts.messages import CANCEL_OUTPUT
from klaude_code.protocol import message, tools
from klaude_code.protocol.models import SessionIdUIExtra, TodoItem, TodoListUIExtra, ToolSideEffect
from klaude_code.tool.core.abc import ToolABC, ToolConcurrencyPolicy
from klaude_code.tool.core.context import GetInterruptResultFn, ToolContext
from klaude_code.tool.core.offload import ToolResultWithOutputPath, offload_tool_output
from klaude_code.tool.file.fs import resolve_existing_read_path
from klaude_code.workspace import resolve_workspace_path

LONG_RUNNING_TOOL_THRESHOLD_SECONDS = 5 * 60
LONG_RUNNING_TOOL_EXCLUDED_NAMES = frozenset({tools.AGENT})
_REPEAT_GUARDED_TOOLS = frozenset({tools.READ, tools.LOOK_AT})

type _FileStamp = tuple[int, int, int]


@dataclass(frozen=True)
class _ReadKey:
    tool_name: str
    arguments: str
    file_path: str | None

    def file_stamp(self, work_dir: Path) -> _FileStamp | None:
        if self.file_path is None:
            return None
        try:
            raw = str(resolve_workspace_path(self.file_path, work_dir))
            info = Path(resolve_existing_read_path(raw)).stat()
        except (OSError, RuntimeError, ValueError):
            return None
        return info.st_mtime_ns, info.st_ctime_ns, info.st_size


@dataclass(frozen=True)
class ToolCallRequest:
    response_id: str | None
    call_id: str
    tool_name: str
    arguments_json: str


@dataclass
class ReadRepeatState:
    """Track consecutive identical read results across model steps."""

    _key: _ReadKey | None = None
    _digest: bytes | None = None
    _file_stamp: _FileStamp | None = None
    _count: int = 0

    def blocks(self, key: _ReadKey | None, file_stamp: _FileStamp | None) -> bool:
        return key is not None and self._key == key and self._file_stamp == file_stamp and self._count >= 2

    def observe(self, key: _ReadKey | None, file_stamp: _FileStamp | None, result: message.ToolResultMessage) -> None:
        if key is None or result.status == "aborted":
            self.clear()
            return
        digest = sha256(f"{result.status}\0{result.output_text}".encode("utf-8", errors="surrogatepass")).digest()
        self._count = self._count + 1 if (self._key, self._file_stamp, self._digest) == (key, file_stamp, digest) else 1
        self._key, self._file_stamp, self._digest = key, file_stamp, digest

    def clear(self) -> None:
        self._key = None
        self._file_stamp = None
        self._digest = None
        self._count = 0


async def _invoke_tool(
    tool_call: ToolCallRequest, registry: dict[str, type[ToolABC]], context: ToolContext
) -> message.ToolResultMessage:
    if tool_call.tool_name not in registry:
        return message.ToolResultMessage(
            call_id=tool_call.call_id,
            output_text=f"Tool {tool_call.tool_name} not exists",
            status="error",
            tool_name=tool_call.tool_name,
        )
    try:
        tool_result = await registry[tool_call.tool_name].call(tool_call.arguments_json, context)
        tool_result.call_id = tool_call.call_id
        tool_result.tool_name = tool_call.tool_name
        return tool_result
    except asyncio.CancelledError:
        # Propagate cooperative cancellation so outer layers can handle interrupts correctly.
        raise
    except Exception as e:
        return message.ToolResultMessage(
            call_id=tool_call.call_id,
            output_text=f"Tool {tool_call.tool_name} execution error: {e.__class__.__name__} {e}",
            status="error",
            tool_name=tool_call.tool_name,
        )


def _limit_tool_output(tool_call: ToolCallRequest, result: message.ToolResultMessage, context: ToolContext) -> None:
    if result.output_text:
        offload = offload_tool_output(
            result.output_text,
            tool_call.tool_name,
            context=context,
            existing_output_path=result.output_path if isinstance(result, ToolResultWithOutputPath) else None,
        )
        result.output_text = offload.output
        if offload.was_truncated:
            result.task_delivery_id = None
            result.task_result_page = None


@dataclass
class ToolExecutionCallStarted:
    """Represents the start of a tool call execution."""

    tool_call: ToolCallRequest
    tool_batch_id: str | None = None
    tool_batch_index: int | None = None
    tool_batch_size: int | None = None


@dataclass
class ToolExecutionResult:
    """Represents the completion of a tool call with its result."""

    tool_call: ToolCallRequest
    tool_result: message.ToolResultMessage
    # Whether this is the last ToolExecutionResult emitted in the current step.
    # Used by UI to decide whether to close the tree prefix.
    is_last_in_step: bool = False
    blocked_repeat: bool = False
    read_file_stamp: _FileStamp | None = None


@dataclass
class ToolExecutionTodoChange:
    """Represents a todo list change side effect emitted by a tool."""

    todos: list[TodoItem]


@dataclass
class ToolExecutionOutputDelta:
    """Represents incremental output emitted while a tool is still running."""

    tool_call: ToolCallRequest
    content: str


@dataclass
class ToolExecutionLongRunning:
    """Represents a tool call that has been running longer than the UI threshold."""

    tool_call: ToolCallRequest
    elapsed_seconds: float


ToolExecutorEvent = (
    ToolExecutionCallStarted
    | ToolExecutionResult
    | ToolExecutionTodoChange
    | ToolExecutionOutputDelta
    | ToolExecutionLongRunning
)


class ToolExecutor:
    """Execute and coordinate a batch of tool calls for a single step.

    The executor is responsible for:
    - Grouping tool calls in emission order
    - Running sequential tools one by one and concurrent tools in parallel
    - Emitting ToolCall/ToolResult events and tool side-effect events
    - Tracking unfinished calls so `on_interrupt()` can synthesize cancellation results
    """

    def __init__(
        self,
        *,
        context: ToolContext,
        registry: dict[str, type[ToolABC]],
        append_history: Callable[[Sequence[message.HistoryEvent]], None],
        repeat_state: ReadRepeatState | None = None,
    ) -> None:
        self._context = context
        self._registry = registry
        self._append_history = append_history
        self._repeat_state = repeat_state if repeat_state is not None else ReadRepeatState()

        self._unfinished_calls: dict[str, ToolCallRequest] = {}
        self._completed_calls: dict[str, ToolExecutionResult] = {}
        self._call_event_emitted: set[str] = set()
        self._concurrent_tasks: set[asyncio.Task[None]] = set()
        self._sub_agent_session_ids: dict[str, str] = {}
        self._tool_interrupt_result_getters: dict[str, GetInterruptResultFn] = {}
        self._tool_batch_info: dict[str, tuple[str, int, int]] = {}

    async def run_tools(self, tool_calls: list[ToolCallRequest]) -> AsyncGenerator[ToolExecutorEvent]:
        """Run tool groups and publish their results in emission order."""

        agent_calls = [tool_call for tool_call in tool_calls if tool_call.tool_name == tools.AGENT]
        if agent_calls:
            batch_id = agent_calls[0].response_id or f"tool-step:{agent_calls[0].call_id}"
            batch_size = len(agent_calls)
            self._tool_batch_info.update(
                {tool_call.call_id: (batch_id, index, batch_size) for index, tool_call in enumerate(agent_calls)}
            )

        for tool_call in tool_calls:
            self._unfinished_calls[tool_call.call_id] = tool_call

        read_keys = [self._read_key(tool_call) for tool_call in tool_calls]
        for start, end in self._tool_call_groups(tool_calls):
            group = tool_calls[start:end]
            for tool_call in group:
                if tool_call.call_id not in self._unfinished_calls:
                    return
                self._call_event_emitted.add(tool_call.call_id)
                yield self._build_tool_call_started(tool_call)
            if not self._unfinished_calls:
                return

            index = start
            async with aclosing(self._run_tool_group(group, read_keys[start:end])) as group_events:
                async for event in group_events:
                    if not self._unfinished_calls:
                        return
                    if not isinstance(event, ToolExecutionResult):
                        yield event
                        continue
                    result = event.tool_result
                    if not event.blocked_repeat:
                        self._repeat_state.observe(read_keys[index], event.read_file_stamp, result)
                    index += 1
                    event.is_last_in_step = index == len(tool_calls)
                    self._commit_result(event)
                    yield event
                    for side_effect_event in self._build_tool_side_effect_events(result):
                        yield side_effect_event

    def on_interrupt(self) -> Iterable[ToolExecutorEvent]:
        """Handle an interrupt by cancelling unfinished tool calls and synthesizing aborted results.

        - Cancels any running concurrent tool tasks so they stop emitting events.
        - Publishes buffered results and synthesizes aborted results for unfinished tools
          in emission order.
        """

        events_to_yield: list[ToolExecutorEvent] = []

        # Cancel running concurrent tool tasks.
        for task in list(self._concurrent_tasks):
            if not task.done():
                task.cancel()
        self._concurrent_tasks.clear()

        if not self._unfinished_calls:
            return events_to_yield

        self._repeat_state.clear()
        unfinished = list(self._unfinished_calls.items())
        for idx, (call_id, tool_call) in enumerate(unfinished):
            if call_id not in self._call_event_emitted:
                events_to_yield.append(self._build_tool_call_started(tool_call))
            result = self._completed_calls.get(call_id)
            if result is None:
                result = ToolExecutionResult(tool_call=tool_call, tool_result=self._interrupt_result(tool_call))
            result.is_last_in_step = idx == len(unfinished) - 1
            self._commit_result(result)
            events_to_yield.append(result)
            events_to_yield.extend(self._build_tool_side_effect_events(result.tool_result))

        return events_to_yield

    def _interrupt_result(self, tool_call: ToolCallRequest) -> message.ToolResultMessage:
        call_id = tool_call.call_id
        session_id = self._sub_agent_session_ids.get(call_id)
        getter = self._tool_interrupt_result_getters.get(call_id)
        result = None
        if getter is not None:
            with suppress(Exception):
                result = getter()
        if result is None:
            result = message.ToolResultMessage(output_text=CANCEL_OUTPUT, status="aborted")
        result.call_id = call_id
        result.tool_name = tool_call.tool_name
        if session_id and result.ui_extra is None:
            result.ui_extra = SessionIdUIExtra(session_id=session_id)
        return result

    def _commit_result(self, event: ToolExecutionResult) -> None:
        call_id = event.tool_call.call_id
        _limit_tool_output(event.tool_call, event.tool_result, self._context)
        self._append_history([event.tool_result])
        self._unfinished_calls.pop(call_id, None)
        self._completed_calls.pop(call_id, None)
        self._call_event_emitted.discard(call_id)
        self._sub_agent_session_ids.pop(call_id, None)
        self._tool_interrupt_result_getters.pop(call_id, None)
        self._tool_batch_info.pop(call_id, None)

    def _register_concurrent_task(self, task: asyncio.Task[None]) -> None:
        self._concurrent_tasks.add(task)

        def _cleanup(completed: asyncio.Task[None]) -> None:
            self._concurrent_tasks.discard(completed)

        task.add_done_callback(_cleanup)

    def _read_key(self, tool_call: ToolCallRequest) -> _ReadKey | None:
        if tool_call.tool_name not in _REPEAT_GUARDED_TOOLS or tool_call.tool_name not in self._registry:
            return None
        try:
            parsed = json.loads(tool_call.arguments_json)
            arguments = json.dumps(parsed, sort_keys=True, separators=(",", ":"))
        except (ValueError, RecursionError):
            return None
        file_path = parsed.get("file_path") if isinstance(parsed, dict) else None
        return _ReadKey(tool_call.tool_name, arguments, file_path if isinstance(file_path, str) else None)

    def _tool_call_groups(self, tool_calls: list[ToolCallRequest]) -> Iterator[tuple[int, int]]:
        start = 0
        group_policy: ToolConcurrencyPolicy | None = None
        for index, tool_call in enumerate(tool_calls):
            tool_cls = self._registry.get(tool_call.tool_name)
            policy = (
                tool_cls.metadata().concurrency_policy if tool_cls is not None else ToolConcurrencyPolicy.SEQUENTIAL
            )
            if policy == ToolConcurrencyPolicy.SEQUENTIAL:
                if start < index:
                    yield start, index
                yield index, index + 1
                start = index + 1
                group_policy = None
            elif group_policy is None:
                group_policy = policy
            elif policy != group_policy:
                if start < index:
                    yield start, index
                start = index
                group_policy = policy
        if start < len(tool_calls):
            yield start, len(tool_calls)

    async def _run_tool_group(
        self, group: list[ToolCallRequest], read_keys: list[_ReadKey | None]
    ) -> AsyncGenerator[ToolExecutorEvent]:
        if len(group) == 1:
            async with aclosing(
                self._run_single_tool_call(group[0], read_key=read_keys[0], check_repeat=True)
            ) as events:
                async for event in events:
                    yield event
            return

        queue: asyncio.Queue[ToolExecutorEvent | BaseException] = asyncio.Queue()
        # Consecutive identical reads need the previous result. Other calls can start immediately.
        committed = [
            asyncio.Event() if key is not None and key == next_key else None
            for key, next_key in zip(read_keys, [*read_keys[1:], None], strict=True)
        ]
        tasks: list[asyncio.Task[None]] = []
        for index, call in enumerate(group):
            task = asyncio.create_task(
                self._forward_tool_call_events(
                    call,
                    queue,
                    check_repeat=index == 0,
                    after=committed[index - 1] if index > 0 else None,
                    read_key=read_keys[index],
                )
            )
            tasks.append(task)
            self._register_concurrent_task(task)

        pending: dict[str, ToolExecutionResult] = {}
        index = 0
        try:
            while index < len(group):
                event = await queue.get()
                if isinstance(event, BaseException):
                    raise event
                if isinstance(event, ToolExecutionResult):
                    pending[event.tool_call.call_id] = event
                    while index < len(group):
                        result = pending.pop(group[index].call_id, None)
                        if result is None:
                            break
                        yield result
                        if settled := committed[index]:
                            settled.set()
                        index += 1
                else:
                    yield event
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _build_tool_call_started(self, tool_call: ToolCallRequest) -> ToolExecutionCallStarted:
        batch_info = self._tool_batch_info.get(tool_call.call_id)
        return ToolExecutionCallStarted(
            tool_call=tool_call,
            tool_batch_id=batch_info[0] if batch_info is not None else None,
            tool_batch_index=batch_info[1] if batch_info is not None else None,
            tool_batch_size=batch_info[2] if batch_info is not None else None,
        )

    async def _forward_tool_call_events(
        self,
        tool_call: ToolCallRequest,
        event_queue: asyncio.Queue[ToolExecutorEvent | BaseException],
        *,
        check_repeat: bool,
        after: asyncio.Event | None,
        read_key: _ReadKey | None,
    ) -> None:
        try:
            if after is not None:
                await after.wait()
            async with aclosing(
                self._run_single_tool_call(tool_call, read_key=read_key, check_repeat=check_repeat or after is not None)
            ) as events:
                async for event in events:
                    if isinstance(event, ToolExecutionResult) and tool_call.call_id in self._unfinished_calls:
                        self._completed_calls[tool_call.call_id] = event
                    event_queue.put_nowait(event)
        except BaseException as exc:
            event_queue.put_nowait(exc)
            raise

    async def _run_single_tool_call(
        self, tool_call: ToolCallRequest, *, read_key: _ReadKey | None, check_repeat: bool
    ) -> AsyncGenerator[ToolExecutorEvent]:
        file_stamp = read_key.file_stamp(self._context.work_dir) if read_key is not None else None
        if check_repeat and self._repeat_state.blocks(read_key, file_stamp):
            change = (
                "change offset or limit, or inspect another file"
                if tool_call.tool_name == tools.READ
                else "change the question or region, or inspect another image"
            )
            yield ToolExecutionResult(
                tool_call=tool_call,
                tool_result=message.ToolResultMessage(
                    call_id=tool_call.call_id,
                    tool_name=tool_call.tool_name,
                    status="error",
                    output_text=(
                        f"Stop repeating this identical {tool_call.tool_name} call. "
                        f"Use the result already in context, or {change}."
                    ),
                ),
                blocked_repeat=True,
            )
            return

        def _record_sub_agent_session_id(session_id: str) -> None:
            if tool_call.call_id not in self._sub_agent_session_ids:
                self._sub_agent_session_ids[tool_call.call_id] = session_id

        def _register_interrupt_result_getter(getter: GetInterruptResultFn) -> None:
            self._tool_interrupt_result_getters[tool_call.call_id] = getter

        event_queue: asyncio.Queue[ToolExecutionOutputDelta | ToolExecutionLongRunning | None] = asyncio.Queue()

        async def _emit_tool_output_delta(content: str) -> None:
            if content:
                await event_queue.put(ToolExecutionOutputDelta(tool_call=tool_call, content=content))

        batch_info = self._tool_batch_info.get(tool_call.call_id)
        call_context = replace(
            self._context,
            record_sub_agent_session_id=_record_sub_agent_session_id,
            register_tool_interrupt_result_getter=_register_interrupt_result_getter,
            emit_tool_output_delta=_emit_tool_output_delta,
            tool_batch_id=batch_info[0] if batch_info is not None else None,
            tool_batch_index=batch_info[1] if batch_info is not None else None,
            tool_batch_size=batch_info[2] if batch_info is not None else None,
        )
        started_at = time.monotonic()
        tool_task = asyncio.create_task(_invoke_tool(tool_call, self._registry, call_context))

        async def _emit_long_running_tool_event() -> None:
            await asyncio.sleep(LONG_RUNNING_TOOL_THRESHOLD_SECONDS)
            if not tool_task.done():
                await event_queue.put(
                    ToolExecutionLongRunning(
                        tool_call=tool_call,
                        elapsed_seconds=time.monotonic() - started_at,
                    )
                )

        async def _finish_event_queue(completed: asyncio.Task[message.ToolResultMessage]) -> None:
            try:
                await completed
            finally:
                await event_queue.put(None)

        long_running_task: asyncio.Task[None] | None = None
        if tool_call.tool_name not in LONG_RUNNING_TOOL_EXCLUDED_NAMES:
            long_running_task = asyncio.create_task(_emit_long_running_tool_event())
        queue_task = asyncio.create_task(_finish_event_queue(tool_task))
        try:
            while True:
                event = await event_queue.get()
                if event is None:
                    break
                yield event

            tool_result: message.ToolResultMessage = await tool_task
        finally:
            if not tool_task.done():
                tool_task.cancel()
            if long_running_task is not None and not long_running_task.done():
                long_running_task.cancel()
            cleanup_tasks = [queue_task]
            if long_running_task is not None:
                cleanup_tasks.append(long_running_task)
            await asyncio.gather(*cleanup_tasks, return_exceptions=True)

        yield ToolExecutionResult(tool_call=tool_call, tool_result=tool_result, read_file_stamp=file_stamp)

    def _build_tool_side_effect_events(self, tool_result: message.ToolResultMessage) -> list[ToolExecutorEvent]:
        side_effects = tool_result.side_effects
        if not side_effects:
            return []

        side_effect_events: list[ToolExecutorEvent] = []

        for side_effect in side_effects:
            if side_effect == ToolSideEffect.TODO_CHANGE:
                todos: list[TodoItem] | None = None
                if isinstance(tool_result.ui_extra, TodoListUIExtra):
                    todos = tool_result.ui_extra.todo_list.todos
                if todos is not None:
                    side_effect_events.append(ToolExecutionTodoChange(todos=todos))

        return side_effect_events
