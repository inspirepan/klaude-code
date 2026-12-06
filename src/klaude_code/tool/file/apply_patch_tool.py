"""ApplyPatch tool providing direct patch application capability."""

import asyncio
import contextlib
import os
from functools import partial
from pathlib import Path

from pydantic import BaseModel

from klaude_code.protocol import llm_param, message, tools
from klaude_code.protocol.models import (
    DiffFileDiff,
    DiffUIExtra,
    FileChangeSummary,
    ToolResultUIExtra,
    ToolStatus,
)
from klaude_code.tool.core.abc import ToolABC, format_validation_error, load_desc, register
from klaude_code.tool.core.context import FileTracker, ToolContext
from klaude_code.tool.file import apply_patch as apply_patch_module
from klaude_code.tool.file.diff_builder import build_structured_file_diff, build_unified_diff_text
from klaude_code.tool.file.fs import (
    TextFileFormat,
    normalize_newlines,
    read_editable_text,
    run_shielded_in_thread,
    track_file_access,
    with_file_mutation_locks,
)
from klaude_code.workspace import WorkspaceEscapeError, resolve_workspace_path

# Official Codex Lark grammar constraining OpenAI Responses freeform `apply_patch` calls.
APPLY_PATCH_LARK_GRAMMAR = """start: begin_patch hunk+ end_patch
begin_patch: "*** Begin Patch" LF
end_patch: "*** End Patch" LF?

hunk: add_hunk | delete_hunk | update_hunk
add_hunk: "*** Add File: " filename LF add_line+
delete_hunk: "*** Delete File: " filename LF
update_hunk: "*** Update File: " filename LF change_move? change?

filename: /(.+)/
add_line: "+" /(.*)/ LF -> line

change_move: "*** Move to: " filename LF
change: (change_context | change_line)+ eof_line?
change_context: ("@@" | "@@ " /(.+)/) LF
change_line: ("+" | "-" | " ") /(.*)/ LF
eof_line: "*** End of File" LF

%import common.LF
"""


@register(tools.APPLY_PATCH)
class ApplyPatchTool(ToolABC):
    class ApplyPatchArguments(BaseModel):
        patch: str

    @classmethod
    def schema(cls) -> llm_param.ToolSchema:
        return llm_param.ToolSchema(
            name=tools.APPLY_PATCH,
            type="function",
            description=load_desc(Path(__file__).parent / "apply_patch_tool.md"),
            parameters={
                "type": "object",
                "properties": {
                    "patch": {
                        "type": "string",
                        "description": """Patch content""",
                    },
                },
                "required": ["patch"],
            },
            freeform_format=llm_param.FreeformToolFormat(definition=APPLY_PATCH_LARK_GRAMMAR),
        )

    @classmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        if arguments.lstrip().startswith("*** Begin Patch"):
            return await cls.call_with_args(cls.ApplyPatchArguments(patch=arguments), context)
        try:
            args = cls.ApplyPatchArguments.model_validate_json(arguments)
        except ValueError as exc:
            return message.ToolResultMessage(status="error", output_text=format_validation_error(exc))
        return await cls.call_with_args(args, context)

    @staticmethod
    def _extract_patch_target_paths(patch_text: str, work_dir: Path) -> list[str]:
        """Extract all workspace-resolved paths referenced by patch headers for deterministic locking."""
        prefixes = ("*** Update File: ", "*** Delete File: ", "*** Add File: ", "*** Move to: ")
        paths: list[str] = []
        for raw_line in patch_text.splitlines():
            for prefix in prefixes:
                if raw_line.startswith(prefix):
                    rel = raw_line[len(prefix) :].strip()
                    if rel:
                        with contextlib.suppress(WorkspaceEscapeError, ValueError):
                            paths.append(str(resolve_workspace_path(rel, work_dir, strict=True)))
                    break
        return paths

    @classmethod
    async def call_with_args(cls, args: ApplyPatchArguments, context: ToolContext) -> message.ToolResultMessage:
        lock_paths = cls._extract_patch_target_paths(args.patch, context.work_dir)
        async with with_file_mutation_locks(lock_paths):
            try:
                (status, output, ui_extra), cancelled = await run_shielded_in_thread(
                    lambda: cls._apply_patch_in_thread(
                        args.patch,
                        context.file_tracker,
                        context.file_change_summary,
                        context.work_dir,
                    )
                )
            except apply_patch_module.DiffError as error:
                return message.ToolResultMessage(status="error", output_text=str(error))
            except Exception as error:  # pragma: no cover  # unexpected errors bubbled to tool result
                return message.ToolResultMessage(status="error", output_text=f"Execution error: {error}")
            if cancelled:
                raise asyncio.CancelledError
        return message.ToolResultMessage(
            status=status,
            output_text=output,
            ui_extra=ui_extra,
        )

    @staticmethod
    def _apply_patch_in_thread(
        patch_text: str,
        file_tracker: FileTracker,
        file_change_summary: FileChangeSummary | None,
        work_dir: Path,
    ) -> tuple[ToolStatus, str, ToolResultUIExtra | None]:
        ap = apply_patch_module
        normalized_start = patch_text.lstrip()
        if not normalized_start.startswith("*** Begin Patch"):
            raise ap.DiffError("apply_patch content must start with *** Begin Patch")

        def resolve_path(path: str) -> str:
            try:
                return str(resolve_workspace_path(path, work_dir, strict=True))
            except WorkspaceEscapeError as error:
                raise ap.DiffError(str(error)) from None

        formats: dict[str, TextFileFormat] = {}

        def open_fn(path: str) -> str:
            resolved = resolve_path(path)
            if not os.path.exists(resolved):
                raise ap.DiffError(f"Missing File: {path}")
            if os.path.isdir(resolved):
                raise ap.DiffError(f"Cannot apply patch to directory: {path}")
            try:
                original = read_editable_text(resolved, errors="strict")
            except (OSError, UnicodeError) as error:
                raise ap.DiffError(f"Failed to read {path}: {error}") from error
            formats[resolved] = original.format
            return original.content

        def write_file(path: str, content: str, file_format: TextFileFormat) -> None:
            resolved = resolve_path(path)
            if os.path.isdir(resolved):
                raise ap.DiffError(f"Cannot overwrite directory: {path}")
            file_format.write(resolved, content)
            formats[resolved] = file_format
            track_file_access(file_tracker, resolved, content_sha256=file_format.hash_content(content))

        def remove_fn(path: str) -> None:
            resolved = resolve_path(path)
            if not os.path.exists(resolved):
                raise ap.DiffError(f"Missing File: {path}")
            if os.path.isdir(resolved):
                raise ap.DiffError(f"Cannot delete directory: {path}")
            os.remove(resolved)
            formats.pop(resolved, None)

            with contextlib.suppress(Exception):  # pragma: no cover - file tracker best-effort
                file_tracker.pop(resolved, None)

        move_write: apply_patch_module.PatchSuccess | None = None

        def write_move_target(path: str, content: str, file_format: TextFileFormat) -> None:
            nonlocal move_write
            target = Path(resolve_path(path))
            exists = target.is_file()
            old_content = None
            if exists:
                with contextlib.suppress(OSError):
                    old_content = read_editable_text(str(target)).content
            write_file(path, content, file_format)
            move_write = ap.PatchSuccess(
                path=path,
                change=ap.FileChange(
                    type=ap.ActionType.UPDATE if exists else ap.ActionType.ADD,
                    old_content=old_content,
                    new_content=content,
                ),
            )

        patch_result = ap.build_patch_result(normalize_newlines(patch_text), open_fn)
        persisted = ap.PatchResult(failures=patch_result.failures)
        status: ToolStatus = "success"
        for success in patch_result.successes:
            applied: list[apply_patch_module.Commit] = []
            try:
                source = resolve_path(success.path)
                file_format = formats.get(source, TextFileFormat())
                for commit in success.commits:
                    writer = write_move_target if commit.changes[success.path].move_path else write_file
                    ap.apply_commit(commit, partial(writer, file_format=file_format), remove_fn)
                    applied.append(commit)
                    move_write = None
            except (ap.DiffError, OSError, UnicodeError) as error:
                persisted.failures.append(ap.PatchFailure(path=success.path, error=str(error)))
                status = "error"
            if applied:
                persisted.successes.append(
                    ap.PatchSuccess(path=success.path, change=ap.flatten_commits(success.path, applied))
                )
            if move_write is not None:
                persisted.successes.append(move_write)
            if status == "error":
                break

        landed_changes = list(ap.iter_successful_changes(persisted))
        output_text = ap.format_patch_result(persisted)
        if not landed_changes:
            raise ap.DiffError(output_text)

        diff_ui = ApplyPatchTool._changes_to_structured_diff(landed_changes)
        if file_change_summary is not None:
            for (change_path, change), file_diff in zip(landed_changes, diff_ui.files, strict=True):
                resolved = resolve_path(change.move_path or change_path)
                if change.type == ap.ActionType.ADD:
                    file_change_summary.record_created(resolved)
                elif change.type == ap.ActionType.DELETE:
                    file_change_summary.record_deleted(resolved)
                elif change.type == ap.ActionType.UPDATE:
                    file_change_summary.record_edited(resolved)
                file_change_summary.add_diff(added=file_diff.stats_add, removed=file_diff.stats_remove, path=resolved)

        return status, output_text, diff_ui if diff_ui.files else None

    @staticmethod
    def _changes_to_structured_diff(
        changes: list[tuple[str, apply_patch_module.FileChange]],
    ) -> DiffUIExtra:
        files: list[DiffFileDiff] = []
        raw_chunks: list[str] = []
        for path, change in changes:
            if change.type == apply_patch_module.ActionType.ADD:
                file_diff = build_structured_file_diff("", change.new_content or "", file_path=path)
                file_diff.change_type = "add"
                files.append(file_diff)
                raw = build_unified_diff_text("", change.new_content or "", from_file="/dev/null", to_file=path)
                if raw:
                    raw_chunks.append(raw)
            elif change.type == apply_patch_module.ActionType.DELETE:
                files.append(
                    DiffFileDiff(
                        file_path=path,
                        lines=[],
                        stats_remove=len((change.old_content or "").splitlines()),
                        change_type="delete",
                    )
                )
            elif change.type == apply_patch_module.ActionType.UPDATE:
                move_path = change.move_path if change.move_path and change.move_path != path else None
                to_path = move_path or path
                file_diff = build_structured_file_diff(
                    change.old_content or "", change.new_content or "", file_path=path
                )
                file_diff.move_path = move_path
                file_diff.change_type = "update"
                files.append(file_diff)
                raw = build_unified_diff_text(
                    change.old_content or "", change.new_content or "", from_file=path, to_file=to_path
                )
                if raw:
                    raw_chunks.append(raw)

        raw_unified_diff = "\n".join(raw_chunks) if raw_chunks else ""
        return DiffUIExtra(files=files, raw_unified_diff=raw_unified_diff)
