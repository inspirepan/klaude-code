"""Durable task references and delivery receipts, not a second session scheduler."""

from __future__ import annotations

import asyncio
import contextlib
import json
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

from klaude_code.const import ProjectPaths
from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import events
from klaude_code.protocol.background_task import (
    ACTIVE_TASK_STATUSES,
    TASK_DELIVERY_ID_PREFIX,
    TASK_DIAGNOSTIC_MAX_CHARS,
    TASK_RECEIPT_INLINE_CHARS,
    TASK_RESULT_SUMMARY_MAX_CHARS,
    AgentActivity,
    AgentToolActivity,
    BackgroundTaskResult,
    BackgroundTaskSnapshot,
    TaskReference,
    TaskRequest,
    TaskResponse,
    TaskResultPage,
    TaskStatus,
    WorktreeResult,
)
from klaude_code.protocol.models import TaskMetadataItem, merge_file_changes
from klaude_code.protocol.shell_task import ShellTaskSnapshot
from klaude_code.protocol.sub_agent import SubAgentResult
from klaude_code.session.session import Session
from klaude_code.tool.core.disk import write_snapshot
from klaude_code.tool.shell.task_manager import ShellTaskManager

_WORKTREE_STATUS_MAX_CHARS = 600


def update_agent_activity(activity: AgentActivity | None, event: events.Event) -> AgentActivity | None:
    if not isinstance(
        event,
        events.StepStartEvent
        | events.ThinkingStartEvent
        | events.ThinkingDeltaEvent
        | events.ThinkingEndEvent
        | events.AssistantTextStartEvent
        | events.AssistantTextDeltaEvent
        | events.AssistantTextEndEvent
        | events.ResponseCompleteEvent
        | events.ToolCallStartEvent
        | events.ToolCallEvent
        | events.ToolResultEvent
        | events.ToolOutputDeltaEvent
        | events.ToolLongRunningEvent
        | events.TaskFinishEvent,
    ):
        return activity
    now = time.time()
    if activity is None:
        activity = AgentActivity(phase="waiting_model", phase_started_at=now, last_event_at=now)
    activity.last_event_at = now
    phase = activity.phase
    if isinstance(event, events.StepStartEvent | events.ThinkingEndEvent | events.AssistantTextEndEvent):
        phase = "waiting_model"
    elif isinstance(event, events.ResponseCompleteEvent):
        phase = "between_steps"
    elif isinstance(event, events.ThinkingStartEvent | events.ThinkingDeltaEvent):
        phase = "thinking"
    elif isinstance(event, events.AssistantTextStartEvent | events.AssistantTextDeltaEvent | events.ToolCallStartEvent):
        phase = "generating"
    elif isinstance(event, events.ToolCallEvent):
        try:
            arguments = json.loads(event.arguments)
        except ValueError:
            arguments = None
        if isinstance(arguments, dict):
            summary = arguments.get("command") or "; ".join(f"{key}={value}" for key, value in arguments.items())
        else:
            summary = event.arguments
        summary = " ".join(str(summary).split())
        activity.active_tools.append(
            AgentToolActivity(
                call_id=event.tool_call_id,
                name=event.tool_name,
                summary=summary[:300] + ("..." if len(summary) > 300 else ""),
                started_at=now,
            )
        )
        phase = "executing_tools"
    elif isinstance(event, events.ToolResultEvent):
        tool = next((tool for tool in activity.active_tools if tool.call_id == event.tool_call_id), None)
        if tool is not None:
            activity.active_tools.remove(tool)
            tool.ended_at = now
            tool.status = event.status
            tool.output_preview = event.result[:600] + ("..." if len(event.result) > 600 else "")
            activity.last_tool = tool
        phase = "executing_tools" if activity.active_tools else "between_steps"
    elif isinstance(event, events.TaskFinishEvent):
        phase = "finished"
        activity.active_tools.clear()
    if activity.active_tools:
        phase = "executing_tools"
    if phase != activity.phase:
        activity.phase = phase
        activity.phase_started_at = now
    return activity


def _git(work_dir: Path, *args: str) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(work_dir), *args], capture_output=True, text=True, errors="replace", check=True
        )
    except subprocess.CalledProcessError as exc:
        raise ValueError(f"git {args[0]} failed: {exc.stderr.strip()[:TASK_DIAGNOSTIC_MAX_CHARS]}") from exc
    return result.stdout.rstrip("\n")


@dataclass(frozen=True)
class _AgentWorktree:
    root: Path
    path: Path
    work_dir: Path
    base: str

    @classmethod
    def create(cls, work_dir: Path, owner: str, task_id: str) -> _AgentWorktree:
        try:
            root = Path(_git(work_dir, "rev-parse", "--show-toplevel")).resolve()
        except (OSError, ValueError) as exc:
            raise ValueError(f'isolation="worktree" requires a Git repository in the current workdir: {exc}') from exc
        relative_dir = work_dir.resolve().relative_to(root)
        try:
            base = _git(root, "rev-parse", "--verify", "HEAD")
        except ValueError as exc:
            raise ValueError('isolation="worktree" requires an existing Git commit at HEAD.') from exc
        storage = (Path.home() / ".klaude" / "worktrees").resolve()
        if storage.is_relative_to(root):
            storage = (Path(tempfile.gettempdir()) / "klaude-worktrees").resolve()
        path = (storage / owner / task_id).resolve()
        if path.is_relative_to(root):
            raise ValueError("Could not find a worktree path outside the Git repository.")
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            _git(root, "worktree", "add", "--detach", str(path), base)
        except (OSError, ValueError) as exc:
            try:
                entries = _git(root, "worktree", "list", "--porcelain", "-z").split("\0")
                if f"worktree {path}" in entries:
                    _git(root, "worktree", "remove", "--force", str(path))
                elif path.exists():
                    path.rmdir()
            except (OSError, ValueError) as cleanup_error:
                raise ValueError(
                    f"Failed checkout may remain at {path}: {cleanup_error}. Original error: {exc}"
                ) from exc
            raise
        return cls(root=root, path=path, work_dir=path / relative_dir, base=base)

    def finish(self) -> WorktreeResult | None:
        status: str | None = None
        try:
            status = _git(self.path, "status", "--porcelain", "--untracked-files=all", "--ignored=matching")
            if not status and _git(self.path, "rev-parse", "HEAD") == self.base:
                _git(self.root, "worktree", "remove", "--force", str(self.path))
                return None
            if len(status) > _WORKTREE_STATUS_MAX_CHARS:
                status = "\n".join(sorted(status.splitlines(), key=lambda line: not line.startswith("!! ")))
        except (OSError, ValueError) as exc:
            return self.report(status, cleanup_error=str(exc))
        return self.report(status)

    def report(self, status: str | None = None, *, cleanup_error: str | None = None) -> WorktreeResult:
        if status is not None and len(status) > _WORKTREE_STATUS_MAX_CHARS:
            status = status[: _WORKTREE_STATUS_MAX_CHARS - 1] + "…"
        return WorktreeResult(
            worktree_path=str(self.path), base_commit=self.base, git_status=status, cleanup_error=cleanup_error
        )


class TaskManager:
    @staticmethod
    def has_durable_agent_results(owner: str, work_dir: Path) -> bool:
        """Detect interrupted/unread agents without loading or reviving tasks."""
        directory = ProjectPaths.for_work_dir(work_dir).session_dir(owner) / "background_tasks"
        for path in directory.glob("*.json"):
            try:
                if path.is_symlink():
                    continue
                task = BackgroundTaskSnapshot.model_validate_json(path.read_text())
                if (
                    task.ref.owner_session_id == owner
                    and task.ref.task_id == path.stem
                    and UUID(task.ref.task_id).hex == task.ref.task_id
                    and task.ref.kind == "agent"
                    and task.awaiting_delivery
                    and not task.expected_stop
                    and not task.output_unavailable
                ):
                    return True
            except (OSError, ValueError):
                continue
        return False

    def __init__(
        self,
        shell: ShellTaskManager | None,
        stop_agent: Callable[[TaskReference], Awaitable[None]],
        emit: Callable[[events.Event], Awaitable[None]],
        *,
        pin_owner: Callable[[str, str, bool], None] | None = None,
        hold_child_admission: Callable[[str, str], AbstractContextManager[None]] | None = None,
        send_agent: Callable[[BackgroundTaskSnapshot, Path, str], Awaitable[tuple[BackgroundTaskSnapshot, str]]]
        | None = None,
    ) -> None:
        self.shell = shell
        self._stop_agent = stop_agent
        self._emit = emit
        self._pin_owner = pin_owner
        self._hold_child_admission = hold_child_admission
        self._send_agent = send_agent
        self._records: dict[str, BackgroundTaskSnapshot] = {}
        self._directories: dict[str, Path] = {}
        self._collectors: dict[str, asyncio.Task[None]] = {}
        self._launches: dict[str, BackgroundTaskSnapshot] = {}
        self._registered: dict[str, asyncio.Event] = {}
        self._done: dict[str, asyncio.Event] = {}
        self._loaded: set[tuple[str, str]] = set()
        self._work_dirs: dict[str, Path] = {}
        self._closed = False
        self._write_locks: dict[str, asyncio.Lock] = {}
        self._persisted: dict[str, str] = {}
        self._load_lock = asyncio.Lock()
        self._settle_locks: dict[str, asyncio.Lock] = {}
        self._settled: set[tuple[str, str]] = set()
        self._restored_results: set[str] = set()
        self._activity: dict[str, AgentActivity] = {}

    def record_agent_event(self, task_id: str, event: events.Event) -> None:
        """Update live facts only; streaming events never cause disk writes or publications."""
        task = self._records.get(task_id)
        if task is None or task.status not in ACTIVE_TASK_STATUSES:
            return
        activity = update_agent_activity(self._activity.get(task_id), event)
        if activity is not None:
            self._activity[task_id] = activity

    async def _persist(self, task: BackgroundTaskSnapshot) -> None:
        task_id = task.ref.task_id
        async with self._write_locks.setdefault(task_id, asyncio.Lock()):
            payload = task.model_dump_json()
            if self._persisted.get(task_id) == payload:
                return
            write = asyncio.create_task(asyncio.to_thread(write_snapshot, self._directories[task_id], task_id, payload))
            cancelled = False
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError:
                    cancelled = True
            write.result()
            self._persisted[task_id] = payload
            if cancelled:
                raise asyncio.CancelledError

    async def _load(self, owner: str, work_dir: Path) -> None:
        async with self._load_lock:
            await self._load_session(owner, work_dir)

    async def _load_session(self, owner: str, work_dir: Path) -> None:
        key = (owner, str(work_dir.resolve()))
        if key in self._loaded:
            return
        if not owner or Path(owner).name != owner or owner in {".", ".."}:
            raise ValueError("Invalid owner session ID")
        directory = ProjectPaths.for_work_dir(work_dir).session_dir(owner) / "background_tasks"
        directory.mkdir(parents=True, exist_ok=True)
        for path in directory.glob("*.json"):
            try:
                if path.is_symlink():
                    continue
                task = BackgroundTaskSnapshot.model_validate_json(path.read_text())
                if task.ref.owner_session_id != owner or task.ref.task_id != path.stem:
                    continue
                if UUID(task.ref.task_id).hex != task.ref.task_id or task.ref.task_id in self._records:
                    continue
                self._directories[task.ref.task_id] = directory
                self._records[task.ref.task_id] = task
                self._persisted[task.ref.task_id] = task.model_dump_json()
                if (
                    task.ref.kind == "agent"
                    and task.awaiting_delivery
                    and not task.expected_stop
                    and not task.output_unavailable
                ):
                    self._restored_results.add(task.ref.task_id)
                if task.ref.kind == "agent" and task.status in ACTIVE_TASK_STATUSES:
                    task.status = "lost"
                    task.ended_at = time.time()
                    task.result = BackgroundTaskResult(
                        text="Klaude process restarted; original agent run was interrupted.", error=True
                    )
                    await self._persist(task)
                done = self._done.setdefault(task.ref.task_id, asyncio.Event())
                if task.status not in ACTIVE_TASK_STATUSES:
                    done.set()
            except (OSError, ValueError):
                continue
        self._loaded.add(key)
        self._work_dirs[owner] = work_dir

    async def _register(self, task: BackgroundTaskSnapshot, work_dir: Path) -> None:
        await self._load(task.ref.owner_session_id, work_dir)
        directory = ProjectPaths.for_work_dir(work_dir).session_dir(task.ref.owner_session_id) / "background_tasks"
        self._directories[task.ref.task_id] = directory
        self._records[task.ref.task_id] = task
        self._done[task.ref.task_id] = asyncio.Event()
        await self._persist(task)

    async def _publish(self, owner: str, work_dir: Path) -> None:
        await self._emit(
            events.BackgroundTasksUpdatedEvent(session_id=owner, tasks=await self.list_tasks(owner, work_dir))
        )

    async def start_agent(
        self,
        owner: str,
        work_dir: Path,
        description: str,
        run: Callable[[str, Callable[[str, str], Awaitable[None]], Path], Awaitable[SubAgentResult]],
        *,
        isolation: Literal["worktree"] | None = None,
        agent_type: str | None = None,
        parent_tool_batch_id: str | None = None,
        parent_tool_batch_index: int | None = None,
        parent_tool_batch_size: int | None = None,
        on_result: Callable[[], Awaitable[None]] | None = None,
    ) -> BackgroundTaskSnapshot:
        if self._closed:
            raise ValueError("Task manager is closed")
        task_id = uuid4().hex
        task = BackgroundTaskSnapshot(
            ref=TaskReference(kind="agent", owner_session_id=owner, task_id=task_id, run_id=task_id),
            status="queued",
            description=description,
            agent_type=agent_type,
            parent_tool_batch_id=parent_tool_batch_id,
            parent_tool_batch_index=parent_tool_batch_index,
            parent_tool_batch_size=parent_tool_batch_size,
            started_at=time.time(),
            delivery_id=f"{TASK_DELIVERY_ID_PREFIX}{task_id}",
        )
        # Pin before the first await: an idle owner cannot be released mid-launch.
        if self._pin_owner is not None:
            self._pin_owner(owner, task_id, True)
        ready: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        ready.add_done_callback(lambda future: future.exception() if not future.cancelled() else None)
        self._launches[task_id] = task
        self._registered[task_id] = asyncio.Event()

        async def collect() -> None:
            admission = contextlib.ExitStack()

            async def started(session_id: str, operation_id: str) -> None:
                if self._hold_child_admission is not None:
                    admission.enter_context(self._hold_child_admission(session_id, operation_id))
                task.ref.session_id = session_id
                task.ref.operation_id = operation_id
                task.status = "stopping" if task.expected_stop else "running"
                await self._persist(task)
                if not ready.done():
                    ready.set_result(None)

            launch_error: Exception | None = None
            worktree: _AgentWorktree | None = None
            outcome: BackgroundTaskResult | None = None
            status: TaskStatus = "lost"
            try:
                try:
                    await self._register(task, work_dir)
                finally:
                    self._registered[task_id].set()
                child_work_dir = work_dir
                if isolation == "worktree":
                    worktree = await asyncio.to_thread(_AgentWorktree.create, work_dir, owner, task_id)
                    child_work_dir = worktree.work_dir
                    if not child_work_dir.is_dir():
                        raise ValueError("Current workdir does not exist at Git HEAD. Launch from a tracked directory.")
                    if not child_work_dir.resolve().is_relative_to(worktree.path):
                        raise ValueError("Current workdir points outside the detached Git worktree.")
                result = await run(task_id, started, child_work_dir)
                outcome = BackgroundTaskResult(
                    text=result.task_result,
                    error=result.error,
                    metadata=result.task_metadata,
                    file_changes=result.file_changes,
                )
                if result.status == "lost":
                    status = "lost"
                elif not result.error:
                    status = "completed"
                elif task.expected_stop or result.status == "stopped":
                    status = "stopped"
                    task.expected_stop = True
                else:
                    status = "failed"
            except asyncio.CancelledError:
                outcome = BackgroundTaskResult(
                    text="Agent collector interrupted; execution cannot be confirmed.", error=True
                )
                if not ready.done():
                    ready.cancel()
                raise
            except Exception as exc:
                outcome = BackgroundTaskResult(text=f"Agent launch/run failed: {exc}", error=True)
                status = "stopped" if task.expected_stop else "failed"
                launch_error = exc
            finally:
                with admission:
                    if worktree is not None and outcome is not None:
                        try:
                            # A detached Bash process must finish before checking its checkout.
                            if task.ref.session_id is not None and task.ref.operation_id is not None:
                                await self.stop_shell_tasks(task.ref.session_id, operation_id=task.ref.operation_id)
                            outcome.worktree = await asyncio.to_thread(worktree.finish)
                        except Exception as exc:
                            outcome.worktree = worktree.report(cleanup_error=str(exc)[:TASK_DIAGNOSTIC_MAX_CHARS])
                task.result = outcome
                task.status = status
                if status == "completed":
                    task.expected_stop = False
                task.ended_at = time.time()
                activity = self._activity.get(task_id)
                if activity is not None:
                    activity.active_tools.clear()
                    if activity.phase != "finished":
                        activity.phase = "finished"
                        activity.phase_started_at = task.ended_at
                try:
                    if task_id in self._directories:
                        await self._persist(task)
                    if on_result is not None:
                        try:
                            await on_result()
                        except Exception as exc:
                            log_debug(f"Deferred task accounting for {task_id}: {exc}", debug_type=DebugType.EXECUTION)
                    with contextlib.suppress(Exception):
                        await self._publish(owner, work_dir)
                finally:
                    self._done.setdefault(task_id, asyncio.Event()).set()
                    if self._pin_owner is not None:
                        self._pin_owner(owner, task_id, False)
                    if not ready.done():
                        if launch_error is not None:
                            ready.set_exception(launch_error)
                        else:
                            ready.set_result(None)

        self._collectors[task_id] = asyncio.create_task(collect(), name=f"agent-collector:{task_id}")

        def collected(future: asyncio.Task[None]) -> None:
            self._collectors.pop(task_id, None)
            self._launches.pop(task_id, None)
            self._registered.pop(task_id, None)
            if future.cancelled():
                return
            error = future.exception()
            if error is not None:
                log_debug(f"Task collector failed for {task_id}: {error}", debug_type=DebugType.EXECUTION)

        self._collectors[task_id].add_done_callback(collected)
        # Parent cancellation never transfers ownership of the collector.
        await asyncio.shield(ready)
        await self._publish(owner, work_dir)
        return task.model_copy(deep=True)

    async def list_tasks(self, owner: str, work_dir: Path) -> list[BackgroundTaskSnapshot]:
        await self._load(owner, work_dir)
        if self.shell is not None:
            for shell in await self.shell.list_tasks(owner, work_dir=work_dir):
                await self.record_shell(shell, work_dir)
        return [self._snapshot(task) for task in self._records.values() if task.ref.owner_session_id == owner]

    def _snapshot(self, task: BackgroundTaskSnapshot) -> BackgroundTaskSnapshot:
        snapshot = task.model_copy(deep=True)
        snapshot.result_read_ranges = []
        if task.ref.task_id in self._activity:
            snapshot.activity = self._activity[task.ref.task_id].model_copy(deep=True)
        # Text is paginated by output/wait, not duplicated in every list/event.
        if snapshot.result is not None:
            snapshot.result.summary = snapshot.result.text[:TASK_RESULT_SUMMARY_MAX_CHARS] or None
            snapshot.result.text = ""
        return snapshot

    async def record_shell(self, shell: ShellTaskSnapshot, work_dir: Path) -> None:
        await self._load(shell.session_id, work_dir)
        task = self._records.get(shell.task_id)
        if task is None:
            task = BackgroundTaskSnapshot(
                ref=TaskReference(
                    kind="shell", owner_session_id=shell.session_id, task_id=shell.task_id, run_id=shell.task_id
                ),
                status=shell.status,
                description=shell.description,
                started_at=shell.started_at,
                delivery_id=f"{TASK_DELIVERY_ID_PREFIX}{shell.task_id}",
                shell=shell.model_copy(deep=True),
                ended_at=shell.ended_at,
                expected_stop=shell.status in {"stopping", "stopped"},
                output_unavailable=shell.output_expired,
            )
            await self._register(task, work_dir)
        else:
            task.status = shell.status
            task.shell = shell.model_copy(deep=True)
            task.ended_at = shell.ended_at
            task.expected_stop = shell.status in {"stopping", "stopped"}
            task.output_unavailable = task.output_unavailable or shell.output_expired
            task.shell.output_expired = task.output_unavailable
            await self._persist(task)
        if task.status not in ACTIVE_TASK_STATUSES:
            self._done[task.ref.task_id].set()

    def _get(self, owner: str, task_id: str) -> BackgroundTaskSnapshot:
        task = self._records.get(task_id)
        if task is None or task.ref.owner_session_id != owner:
            raise ValueError("Task not found in this owner session")
        return task

    async def manage(
        self, session_id: str, work_dir: Path, request: TaskRequest, *, activity: asyncio.Event | None = None
    ) -> TaskResponse:
        tasks = await self.list_tasks(session_id, work_dir)
        if request.action == "list":
            if request.status is not None:
                tasks = [task for task in tasks if task.status == request.status]
            if "limit" in request.model_fields_set:
                tasks = tasks[: request.limit]
            return TaskResponse(tasks=tasks)
        if request.task_id is None:
            raise ValueError("task_id is required except for list")
        task = self._get(session_id, request.task_id)
        if request.action == "stop":
            await self.stop_task(session_id, task.ref.task_id)
        if request.action == "send":
            if task.ref.kind != "agent":
                raise ValueError("action=send is only supported for Agent tasks")
            if not request.message:
                raise ValueError("message is required for action=send")
            if task.status == "stopping":
                raise ValueError(f"Agent task {task.ref.task_id} is stopping and cannot accept messages.")
            if self._send_agent is None or not task.ref.session_id:
                raise ValueError("Agent task cannot accept messages right now")
            target_task, delivery_note = await self._send_agent(task, work_dir, request.message)
            return TaskResponse(
                tasks=[self._snapshot(target_task)],
                output=delivery_note,
                output_unavailable=target_task.output_unavailable,
            )
        interrupted = False
        if request.action == "wait" and not self._done[task.ref.task_id].is_set():
            if task.ref.kind == "shell":
                assert self.shell is not None
                waiter = asyncio.create_task(
                    self.shell.wait_task(session_id, task.ref.task_id, wait_ms=request.wait_ms)
                )
            else:
                waiter = asyncio.create_task(self._done[task.ref.task_id].wait())
            steering = asyncio.create_task(activity.wait()) if activity is not None else None
            try:
                waits = {waiter} if steering is None else {waiter, steering}
                finished, _ = await asyncio.wait(
                    waits, timeout=request.wait_ms / 1000, return_when=asyncio.FIRST_COMPLETED
                )
                interrupted = (
                    steering is not None and steering in finished and not self._done[task.ref.task_id].is_set()
                )
            finally:
                for future in (waiter, steering):
                    if future is not None:
                        future.cancel()
                await asyncio.gather(
                    *(future for future in (waiter, steering) if future is not None), return_exceptions=True
                )
        await self.list_tasks(session_id, work_dir)
        interrupted = interrupted and task.status in ACTIVE_TASK_STATUSES
        response = TaskResponse(
            tasks=[self._snapshot(task)], interrupted_wait=interrupted, output_unavailable=task.output_unavailable
        )
        if request.action in {"output", "wait"} and request.view == "result":
            output_available = True
            if task.output_unavailable:
                response.output = "Output expired or unavailable."
                output_available = False
            elif task.ref.kind == "shell":
                assert self.shell is not None
                try:
                    page = await self.shell.read_output(
                        session_id, task.ref.task_id, offset=request.offset, limit=request.limit
                    )
                    response.output, response.next_offset, response.truncated = (
                        page.output,
                        page.next_offset,
                        page.truncated,
                    )
                except (FileNotFoundError, ValueError) as exc:
                    if isinstance(exc, ValueError) and str(exc) != "Shell task not found in this session":
                        raise
                    response.output = "Output expired or unavailable."
                    output_available = False
                    task.output_unavailable = True
                    if task.shell is not None:
                        task.shell.output_expired = True
                    await self._persist(task)
                    response.output_unavailable = True
                    response.tasks = [self._snapshot(task)]
            elif task.result is not None:
                data = task.result.text.encode("utf-8")
                end = min(len(data), request.offset + request.limit)
                while end < len(data) and data[end] & 0xC0 == 0x80:
                    end += 1
                response.output = data[request.offset : end].decode("utf-8", errors="replace")
                response.next_offset, response.truncated = end, end < len(data)
                if (
                    task.status not in ACTIVE_TASK_STATUSES
                    and not task.result_read
                    and request.offset < end
                    and (request.offset > 0 or response.truncated)
                ):
                    response.result_page = TaskResultPage(delivery_id=task.delivery_id, start=request.offset, end=end)
            if (
                task.status not in ACTIVE_TASK_STATUSES
                and request.offset == 0
                and not response.truncated
                and output_available
            ):
                response.delivery_id = task.delivery_id
        return response

    async def completion_receipt(self, owner: str, work_dir: Path, task_id: str) -> TaskResponse:
        response = await self.manage(
            owner,
            work_dir,
            TaskRequest(action="output", task_id=task_id, limit=4 * TASK_RECEIPT_INLINE_CHARS),
        )
        if response.truncated or len(response.output) > TASK_RECEIPT_INLINE_CHARS:
            response.summary = response.output[:TASK_DIAGNOSTIC_MAX_CHARS].strip()
            response.output = ""
            response.next_offset = 0
            response.truncated = True
            response.delivery_id = None
            response.result_page = None
        return response

    async def stop_task(self, owner: str, task_id: str) -> None:
        launch = self._launches.get(task_id)
        if launch is not None and launch.ref.owner_session_id == owner:
            await self._registered[task_id].wait()
            if task_id not in self._records:
                await self._done.setdefault(task_id, asyncio.Event()).wait()
                return
        task = self._get(owner, task_id)
        if task.status not in ACTIVE_TASK_STATUSES:
            return
        task.expected_stop = True
        task.status = "stopping"
        await self._persist(task)
        if task.ref.kind == "shell":
            assert self.shell is not None
            await self.record_shell(await self.shell.stop_task(owner, task_id), self._work_dirs[owner])
        else:
            # A queued launch must first register its operation identity.
            while task.ref.operation_id is None and not self._done[task_id].is_set():
                await asyncio.sleep(0.001)
            if not self._done[task_id].is_set():
                await self._stop_agent(task.ref.model_copy(deep=True))
                await self._done[task_id].wait()

    async def stop_sub_agents(self, owner: str, work_dir: Path) -> None:
        collectors = {
            task_id: self._collectors[task_id]
            for task_id, task in self._launches.items()
            if task.ref.owner_session_id == owner
        }
        await asyncio.gather(*(self._registered[task_id].wait() for task_id in collectors))
        tasks = await self.list_tasks(owner, work_dir)
        results = await asyncio.gather(
            *(
                self.stop_task(owner, task.ref.task_id)
                for task in tasks
                if task.ref.kind == "agent" and task.status in ACTIVE_TASK_STATUSES
            ),
            return_exceptions=True,
        )
        failures = [result for result in results if isinstance(result, Exception)]
        if failures:
            raise RuntimeError("Stopping child tasks failed: " + "; ".join(str(exc) for exc in failures))
        await asyncio.gather(*collectors.values(), return_exceptions=True)

    async def pending_results(self, owner: str, work_dir: Path) -> list[BackgroundTaskSnapshot]:
        return [
            task
            for task in await self.list_tasks(owner, work_dir)
            if task.status not in ACTIVE_TASK_STATUSES
            and task.awaiting_delivery
            and not task.expected_stop
            and not task.output_unavailable
        ]

    async def stop_all_tasks(self, owner: str, work_dir: Path) -> None:
        results = await asyncio.gather(
            self.stop_sub_agents(owner, work_dir), self.stop_shell_tasks(owner), return_exceptions=True
        )
        await self.list_tasks(owner, work_dir)
        failures = [result for result in results if isinstance(result, Exception)]
        if failures:
            raise RuntimeError("Stopping owned tasks failed: " + "; ".join(str(exc) for exc in failures))

    async def stop_shell_tasks(self, owner: str, *, operation_id: str | None = None) -> None:
        if self.shell is not None:
            await self.shell.stop_session(owner, operation_id=operation_id)

    async def settle_agent_results(self, session: Session) -> None:
        """Apply durable per-run accounting once, independently of any parent turn."""
        async with self._settle_locks.setdefault(session.id, asyncio.Lock()):
            await self._settle_agent_results(session)

    async def _settle_agent_results(self, session: Session) -> None:
        await self._load(session.id, session.work_dir)
        batch: list[TaskMetadataItem] = []
        for task in self._records.values():
            if task.ref.owner_session_id != session.id or task.ref.kind != "agent" or task.result is None:
                continue
            if (session.id, task.ref.task_id) in self._settled:
                continue
            if task.ref.task_id not in session.background_task_ids:
                merge_file_changes(session.file_change_summary, task.result.file_changes or [])
                session.background_task_ids.add(task.ref.task_id)
            batch.append(
                TaskMetadataItem(
                    background_task_id=task.ref.task_id,
                    sub_agent_task_metadata=[task.result.metadata] if task.result.metadata is not None else [],
                )
            )
        if batch:
            session.append_history(batch, deduplicate_background_tasks=True)
            await session.wait_for_background_task_flush()
        self._settled.update(
            (session.id, item.background_task_id) for item in batch if item.background_task_id is not None
        )

    async def acknowledge(
        self,
        owner: str,
        delivery_id: str,
        *,
        notification_delivered: bool = False,
        result_read: bool = True,
        read_ranges: list[tuple[int, int]] | None = None,
    ) -> bool:
        for task in list(self._records.values()):
            if (
                task.ref.owner_session_id == owner
                and task.delivery_id == delivery_id
                and task.status not in ACTIVE_TASK_STATUSES
            ):
                task.notification_delivered |= notification_delivered
                task.result_read |= result_read
                if read_ranges and not task.result_read and task.result is not None:
                    total = len(task.result.text.encode("utf-8"))
                    merged: list[tuple[int, int]] = []
                    for start, end in sorted([*task.result_read_ranges, *read_ranges]):
                        if not 0 <= start < end <= total:
                            continue
                        if merged and start <= merged[-1][1]:
                            previous_start, previous_end = merged[-1]
                            merged[-1] = (previous_start, max(previous_end, end))
                        else:
                            merged.append((start, end))
                    task.result_read = bool(merged and merged[0] == (0, total))
                    task.result_read_ranges = merged
                if task.result_read:
                    task.result_read_ranges.clear()
                await self._persist(task)
                return task.result_read
        return False

    def active_owner_ids(self) -> set[str]:
        return {task.ref.owner_session_id for task in self._launches.values()} | {
            task.ref.owner_session_id
            for task in self._records.values()
            if task.status in ACTIVE_TASK_STATUSES or task.ref.task_id in self._collectors
        }

    def session_tasks_snapshot(self, owner: str) -> list[BackgroundTaskSnapshot]:
        """Read already loaded task facts without loading or changing execution."""
        records = {**self._records, **self._launches}
        return [self._snapshot(task) for task in records.values() if task.ref.owner_session_id == owner]

    def has_restored_results(self, owner: str) -> bool:
        """Recovered reports need an operator-established continuation path."""
        return any(
            task_id in self._restored_results
            and task.ref.owner_session_id == owner
            and task.awaiting_delivery
            and not task.expected_stop
            and not task.output_unavailable
            for task_id, task in self._records.items()
        )

    async def aclose(self) -> None:
        self._closed = True
        collectors = list(self._collectors.values())
        await asyncio.gather(*(registered.wait() for registered in self._registered.values()))
        await asyncio.gather(
            *(
                self.stop_task(task.ref.owner_session_id, task.ref.task_id)
                for task in list(self._records.values())
                if task.ref.kind == "agent" and task.status in ACTIVE_TASK_STATUSES
            )
        )
        await asyncio.gather(*collectors, return_exceptions=True)
