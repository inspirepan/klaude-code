from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from pathlib import Path
from types import SimpleNamespace
from typing import Any, TypeVar, cast

import pytest

from klaude_code.agent.cache_warmer import CacheWarmer
from klaude_code.agent.runtime import config_ops as runtime_mod
from klaude_code.protocol import events, op, user_interaction
from klaude_code.session.session import Session

T = TypeVar("T")


def arun[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_home(isolated_home: Path) -> Path:  # pyright: ignore[reportUnusedFunction]
    return isolated_home


class _FakeAgentOperationHandler:
    def __init__(self, session: Session) -> None:
        self._agent = SimpleNamespace(session=session, cache_warmer=CacheWarmer(session, lambda: "streaming"))

    async def ensure_agent(self, session_id: str) -> Any:
        assert session_id == self._agent.session.id
        return self._agent

    def cancel_auto_away_summary(self, session_id: str) -> None:
        assert session_id == self._agent.session.id


def test_get_session_stats_operation_emits_status_event(tmp_path: Path) -> None:
    async def _test() -> None:
        session = Session(work_dir=tmp_path)
        emitted: list[events.Event] = []

        async def _emit_event(event: events.Event) -> None:
            emitted.append(event)

        async def _request_user_interaction(
            _session_id: str,
            _request_id: str,
            _source: user_interaction.UserInteractionSource,
            _payload: user_interaction.UserInteractionRequestPayload,
        ) -> user_interaction.UserInteractionResponse:
            return user_interaction.UserInteractionResponse(status="cancelled", payload=None)

        handler = runtime_mod.ConfigHandler(
            agent_operation_handler=cast(Any, _FakeAgentOperationHandler(session)),
            model_switcher=cast(Any, object()),
            emit_event=_emit_event,
            request_user_interaction=_request_user_interaction,
            current_session_id=lambda: session.id,
            on_model_change=None,
        )

        await handler.handle_get_session_stats(op.GetSessionStatsOperation(session_id=session.id))
        assert len(emitted) == 1
        assert isinstance(emitted[0], events.SessionStatsEvent)
        assert emitted[0].stats.session_id == session.id
        assert emitted[0].stats.cache_warming is not None
        assert emitted[0].stats.cache_warming.reason == "waiting for first request"

    arun(_test())
