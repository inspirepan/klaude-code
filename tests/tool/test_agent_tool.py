import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from klaude_code.protocol.models import SubAgentState
from klaude_code.protocol.sub_agent import SubAgentResult
from klaude_code.tool.agent_tool import AgentTool
from klaude_code.tool.core.context import TodoContext, ToolContext


@pytest.mark.parametrize(
    ("options", "error"),
    [
        ({"isolation": "worktree"}, None),
        ({"isolation": "worktree", "workdir": ""}, None),
        ({"isolation": "worktree", "workdir": "   "}, None),
        ({"isolation": "", "workdir": ""}, None),
        ({"isolation": "worktree", "workdir": "."}, "Omit workdir"),
        ({"isolation": "worktree", "type": "general-purpose-fork-context"}, "independent-context"),
        ({"isolation": "unknown"}, 'isolation must be "worktree" or null'),
    ],
)
def test_worktree_isolation_tool_argument(tmp_path: Path, options: dict[str, str], error: str | None) -> None:
    schema = AgentTool.schema().parameters
    assert schema["properties"]["isolation"]["enum"] == ["worktree", None]
    assert "isolation" not in schema["required"]
    runner = AsyncMock(return_value=SubAgentResult(task_result="started", session_id="child"))
    context = ToolContext(
        file_tracker={},
        todo_context=TodoContext(get_todos=lambda: [], set_todos=lambda _todos: None),
        session_id="parent",
        work_dir=tmp_path,
        run_subtask=runner,
    )
    result = asyncio.run(AgentTool.call(json.dumps({"description": "test", "prompt": "run", **options}), context))
    if error is None:
        assert result.status == "success"
        call = runner.await_args
        assert call is not None
        state = call.args[0]
        expected_isolation = "worktree" if options.get("isolation") == "worktree" else None
        assert isinstance(state, SubAgentState) and state.isolation == expected_isolation and state.work_dir is None
    else:
        assert result.status == "error" and error in result.output_text
        runner.assert_not_awaited()
