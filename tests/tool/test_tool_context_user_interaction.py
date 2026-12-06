from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from klaude_code.protocol import user_interaction
from klaude_code.tool.core.context import TodoContext, ToolContext


def test_tool_context_can_attach_user_interaction_callback() -> None:
    todo_context = TodoContext(get_todos=lambda: [], set_todos=lambda todos: None)
    context = ToolContext(file_tracker={}, todo_context=todo_context, session_id="s1", work_dir=Path("/tmp"))

    async def _callback(
        _request_id: str,
        _source: user_interaction.UserInteractionSource,
        _payload: user_interaction.UserInteractionRequestPayload,
        _tool_call_id: str | None,
    ) -> user_interaction.UserInteractionResponse:
        raise RuntimeError("not called")

    replaced = replace(context, request_user_interaction=_callback)

    assert context.request_user_interaction is None
    assert replaced.request_user_interaction is _callback
