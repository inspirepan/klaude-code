import asyncio
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock

from klaude_code.agent.runtime.task_manager import TaskManager
from klaude_code.protocol.background_task import TaskRequest
from klaude_code.protocol.sub_agent import SubAgentResult
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.manage_tasks_tool import ManageTasksTool


def test_manage_tasks_list_status_filter_and_limit(tmp_path: Path) -> None:
    async def test() -> None:
        manager = TaskManager(None, AsyncMock(), AsyncMock())
        context = ToolContext(
            file_tracker={},
            todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda _todos: None),
            session_id="owner",
            work_dir=tmp_path,
            task_control=manager,
        )

        async def complete(
            task_id: str, started: Callable[[str, str], Awaitable[None]], _work_dir: Path
        ) -> SubAgentResult:
            await started("child", "run")
            return SubAgentResult(task_result="ok", session_id="child")

        async def fail(task_id: str, started: Callable[[str, str], Awaitable[None]], _work_dir: Path) -> SubAgentResult:
            await started("child", "run")
            return SubAgentResult(task_result="failed", session_id="child", error=True)

        try:
            records = []
            for run in (complete, fail, fail):
                task = await manager.start_agent("owner", tmp_path, "test", run)
                await manager.manage("owner", tmp_path, TaskRequest(action="wait", task_id=task.ref.task_id))
                records.append(task.ref.task_id)
            legacy = await ManageTasksTool.call('{"action":"list"}', context)
            assert all(task_id in legacy.output_text for task_id in records)
            limited = await ManageTasksTool.call('{"action":"list","status":"failed","limit":1}', context)
            assert limited.status == "success"
            assert records[1] in limited.output_text and "Status: failed" in limited.output_text
            assert records[0] not in limited.output_text and records[2] not in limited.output_text
            assert limited.task_delivery_id is None
        finally:
            await manager.aclose()

    asyncio.run(test())
