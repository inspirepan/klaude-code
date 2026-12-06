from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar, cast
from unittest.mock import AsyncMock

from klaude_code.app.runtime_facade import RuntimeFacade
from klaude_code.protocol import events, user_interaction
from klaude_code.protocol.user_interaction import PendingUserInteractionRequest
from klaude_code.tool.shell.task_manager import ShellTaskManager

T = TypeVar("T")


def arun[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def _pending_request(request_id: str, session_id: str) -> PendingUserInteractionRequest:
    return PendingUserInteractionRequest(
        request_id=request_id,
        session_id=session_id,
        source="tool",
        tool_call_id=None,
        payload=user_interaction.AskUserQuestionRequestPayload(
            questions=[
                user_interaction.AskUserQuestionQuestion(
                    id="q1",
                    header="h",
                    question="q",
                    options=[
                        user_interaction.AskUserQuestionOption(id="o1", label="A", description="d"),
                        user_interaction.AskUserQuestionOption(id="o2", label="B", description="d"),
                    ],
                )
            ]
        ),
    )


def test_close_session_force_emits_interaction_cancelled_and_resolved_events() -> None:
    class _StubSessionRegistry:
        def __init__(self) -> None:
            self.cancelled = [_pending_request("req1", "s1")]

        def cancel_pending_interactions_with_requests(
            self,
            *,
            session_id: str | None = None,
        ) -> list[PendingUserInteractionRequest]:
            assert session_id == "s1"
            return list(self.cancelled)

        async def close_session(self, session_id: str, *, force: bool = False) -> bool:
            assert session_id == "s1"
            assert force is True
            return True

        def get_session_actor(self, session_id: str) -> None:
            assert session_id == "s1"

    class _StubOperationDispatcher:
        def __init__(self) -> None:
            self.events: list[tuple[events.Event, dict[str, str | None]]] = []
            self.cancelled_side_questions: list[str] = []

        def cancel_side_questions(self, session_id: str) -> None:
            self.cancelled_side_questions.append(session_id)

        async def stop_auxiliary_tasks(self, session_id: str | None = None) -> None:
            assert session_id == "s1"

        async def handle_stop_sub_agents(self, operation: Any) -> None:
            assert operation.session_id == "s1"

        async def handle_interrupt(self, operation: Any) -> None:
            assert operation.session_id == "s1"

        async def emit_event(
            self,
            event: events.Event,
            *,
            operation_id: str | None = None,
            task_id: str | None = None,
            causation_id: str | None = None,
        ) -> None:
            self.events.append(
                (
                    event,
                    {
                        "operation_id": operation_id,
                        "task_id": task_id,
                        "causation_id": causation_id,
                    },
                )
            )

    async def _test() -> None:
        runtime_any = cast(Any, object.__new__(RuntimeFacade))
        runtime_any._session_leases = {}
        runtime_any.session_registry = _StubSessionRegistry()
        runtime_any._operation_dispatcher = _StubOperationDispatcher()
        runtime_any.shell_task_manager = ShellTaskManager()

        runtime = cast(RuntimeFacade, runtime_any)
        closed = await RuntimeFacade.close_session(runtime, "s1", force=True)
        assert closed is True

        executor = runtime_any._operation_dispatcher
        recorded = executor.events
        assert len(recorded) == 2

        first_event, first_meta = recorded[0]
        second_event, second_meta = recorded[1]

        assert isinstance(first_event, events.UserInteractionCancelledEvent)
        assert first_event.request_id == "req1"
        assert first_event.reason == "session_close"
        assert first_meta["causation_id"] == "req1"

        assert isinstance(second_event, events.UserInteractionResolvedEvent)
        assert second_event.request_id == "req1"
        assert second_event.status == "cancelled"
        assert second_meta["causation_id"] == "req1"

        # A closed session must not keep a side-question answer writing to it.
        assert executor.cancelled_side_questions == ["s1"]

    arun(_test())


def test_runtime_stop_flushes_sessions(tmp_path: Path) -> None:
    class _StubSession:
        def __init__(self, work_dir: Path) -> None:
            self.work_dir = work_dir
            self.flushed = False

        async def wait_for_flush(self) -> None:
            self.flushed = True

    class _StubRuntime:
        def __init__(self, session_id: str, session: _StubSession) -> None:
            self.session_id = session_id
            self._agent = SimpleNamespace(session=session, stop_cache_warming=AsyncMock())

        def get_agent(self) -> Any:
            return self._agent

    class _StubSessionRegistry:
        def __init__(self, runtime: _StubRuntime) -> None:
            self.runtime = runtime
            self.stopped = False

        def list_session_actors(self) -> list[_StubRuntime]:
            return [self.runtime]

        async def stop(self) -> None:
            self.stopped = True

    class _StubOperationDispatcher:
        def __init__(self, task: asyncio.Task[None]) -> None:
            self.task = task
            self.cleared = False

        def cancel_pending_user_interactions(self, *, session_id: str | None = None) -> list[Any]:
            assert session_id is None
            return []

        async def emit_event(
            self,
            event: events.Event,
            *,
            operation_id: str | None = None,
            task_id: str | None = None,
            causation_id: str | None = None,
        ) -> None:
            raise AssertionError(f"unexpected event: {event}")

        def list_active_tasks(self) -> list[Any]:
            return [SimpleNamespace(task=self.task)]

        async def stop_auxiliary_tasks(self, session_id: str | None = None) -> None:
            assert session_id is None

        def clear_active_tasks(self) -> None:
            self.cleared = True

    class _StubOperationAwaiter:
        def __init__(self) -> None:
            self.stopped = False

        async def stop(self) -> None:
            self.stopped = True

    async def _test() -> None:
        runtime_any = cast(Any, object.__new__(RuntimeFacade))
        runtime_any._session_leases = {}
        session = _StubSession(tmp_path)
        actor = _StubRuntime("s1", session)
        runtime_any.session_registry = _StubSessionRegistry(actor)

        task = asyncio.create_task(asyncio.sleep(10))
        runtime_any._operation_dispatcher = _StubOperationDispatcher(task)
        runtime_any._operation_awaiter = _StubOperationAwaiter()
        runtime_any._stopped = False
        runtime_any.task_manager = SimpleNamespace(aclose=AsyncMock())
        runtime_any.shell_task_manager = ShellTaskManager()

        runtime = cast(RuntimeFacade, runtime_any)
        await RuntimeFacade.stop(runtime)

        assert task.cancelled() is True
        assert session.flushed is True
        assert runtime_any.session_registry.stopped is True
        assert runtime_any._operation_awaiter.stopped is True
        assert runtime_any._operation_dispatcher.cleared is True

    arun(_test())
