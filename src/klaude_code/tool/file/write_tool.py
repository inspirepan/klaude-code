from __future__ import annotations

import asyncio
import os
from pathlib import Path

from pydantic import BaseModel

from klaude_code.protocol import llm_param, message, tools
from klaude_code.protocol.models import MarkdownDocUIExtra, ToolResultUIExtra
from klaude_code.tool.core.abc import (
    ToolABC,
    ToolConcurrencyPolicy,
    ToolMetadata,
    format_validation_error,
    load_desc,
    register,
)
from klaude_code.tool.core.context import ToolContext
from klaude_code.tool.file.diff_builder import build_structured_diff, build_structured_file_diff
from klaude_code.tool.file.fs import (
    TextFileFormat,
    load_and_verify_tracked_file,
    normalize_newlines,
    run_shielded_in_thread,
    track_file_access,
    with_file_mutation_lock,
)
from klaude_code.workspace import resolve_workspace_path


class WriteArguments(BaseModel):
    file_path: str
    content: str


@register(tools.WRITE)
class WriteTool(ToolABC):
    @classmethod
    def metadata(cls) -> ToolMetadata:
        return ToolMetadata(concurrency_policy=ToolConcurrencyPolicy.CONCURRENT_WRITE)

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name=tools.WRITE,
            type="function",
            description=load_desc(Path(__file__).parent / "write_tool.md"),
            parameters={
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "The absolute path to the file to write (must be absolute, not relative)",
                    },
                    "content": {
                        "type": "string",
                        "description": "The content to write to the file",
                    },
                },
                "required": ["file_path", "content"],
                "additionalProperties": False,
            },
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        try:
            args = WriteArguments.model_validate_json(arguments)
        except ValueError as e:  # pragma: no cover - defensive
            return message.ToolResultMessage(status="error", output_text=format_validation_error(e))

        file_path = str(resolve_workspace_path(args.file_path, context.work_dir))

        async with with_file_mutation_lock(file_path):
            return await cls._call_locked(args, file_path, context)

    @classmethod
    async def _call_locked(
        cls, args: WriteArguments, file_path: str, context: ToolContext
    ) -> message.ToolResultMessage:
        if os.path.isdir(file_path):
            return message.ToolResultMessage(
                status="error",
                output_text="<tool_use_error>Illegal operation on a directory: write</tool_use_error>",
            )

        file_tracker = context.file_tracker
        exists = os.path.exists(file_path)
        before = ""
        file_format = TextFileFormat()

        if exists:
            loaded = await load_and_verify_tracked_file(file_tracker, file_path, action="overwrite")
            if isinstance(loaded, str):
                return message.ToolResultMessage(status="error", output_text=loaded)
            before = loaded.content
            file_format = loaded.format

        content = normalize_newlines(args.content) if file_format.newline != "\n" else args.content
        try:
            _, cancelled = await run_shielded_in_thread(lambda: file_format.write(file_path, content))
        except (OSError, UnicodeError) as e:  # pragma: no cover
            return message.ToolResultMessage(status="error", output_text=f"<tool_use_error>{e}</tool_use_error>")

        normalized_after = normalize_newlines(content)
        track_file_access(file_tracker, file_path, content_sha256=file_format.hash_content(normalized_after))
        if cancelled:
            raise asyncio.CancelledError

        # For new markdown files, render content as markdown; otherwise build a single structured diff.
        ui_extra: ToolResultUIExtra | None
        if file_path.endswith(".md") and not exists:
            ui_extra = MarkdownDocUIExtra(file_path=file_path, content=args.content)
            if context.file_change_summary is not None:
                file_diff = build_structured_file_diff(before, normalized_after, file_path=file_path)
                context.file_change_summary.record_created(file_path)
                context.file_change_summary.add_diff(
                    added=file_diff.stats_add,
                    removed=file_diff.stats_remove,
                    path=file_path,
                )
        else:
            diff_ui = build_structured_diff(before, normalized_after, file_path=file_path)
            ui_extra = diff_ui
            if context.file_change_summary is not None:
                if exists:
                    context.file_change_summary.record_edited(file_path)
                else:
                    context.file_change_summary.record_created(file_path)
                context.file_change_summary.add_diff(
                    added=diff_ui.files[0].stats_add,
                    removed=diff_ui.files[0].stats_remove,
                    path=file_path,
                )

        if exists:
            output_msg = f"The file {file_path} has been updated successfully."
        else:
            output_msg = f"File created successfully at: {file_path}"
        return message.ToolResultMessage(status="success", output_text=output_msg, ui_extra=ui_extra)
