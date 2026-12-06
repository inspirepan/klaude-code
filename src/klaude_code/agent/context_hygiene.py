"""Cache-stable reductions of the request view of a session."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from klaude_code.protocol import message, tools
from klaude_code.session import Session
from klaude_code.workspace import resolve_workspace_path

_MIN_WRITE_CHARS = 2_000
_WRITE_FOLD_BATCH_CHARS = 40_000
_MIN_PRUNE_BATCH_CHARS = 16_000
_RECENT_TOOL_BATCHES = 2
_FOLDED_WRITE_CONTENT = "[Content omitted because a later successful Write replaced this file.]"
_OFFLOAD_HEADER = re.compile(
    r"\A<system-reminder>Output truncated due to length\. [^\n]*?Full output saved to: (.+?) </system-reminder>\n\n"
)


@dataclass
class ContextHygieneState:
    """Keep one instance per live session and share it across requests and retries."""

    folded_up_to_index: int = 0
    _history_length: int = 0
    _history_tail: message.HistoryEvent | None = None
    _boundary: message.CompactionEntry | None = None
    _folded_writes: dict[str, str] = field(default_factory=dict)
    _pruned_outputs: dict[str, str] = field(default_factory=dict)

    def _sync(self, history: list[message.HistoryEvent]) -> bool:
        boundary = next((item for item in reversed(history) if isinstance(item, message.CompactionEntry)), None)
        old_length = self._history_length
        replaced_tail = old_length > 0 and (
            len(history) < old_length or history[old_length - 1] is not self._history_tail
        )
        reset = boundary is not self._boundary or replaced_tail
        if reset:
            self.folded_up_to_index = 0
            self._folded_writes.clear()
            self._pruned_outputs.clear()

        self._boundary = boundary
        self._history_length = len(history)
        self._history_tail = history[-1] if history else None

        # Rehydrate persisted append-only hygiene projections after the active compaction boundary.
        if reset or (not self._folded_writes and not self._pruned_outputs):
            boundary_idx = next(
                (i for i in range(len(history) - 1, -1, -1) if history[i] is boundary),
                -1,
            )
            for item in history[boundary_idx + 1 :]:
                if isinstance(item, message.ContextEditEntry):
                    if item.folded_writes:
                        self._folded_writes.update(item.folded_writes)
                    if item.pruned_outputs:
                        self._pruned_outputs.update(item.pruned_outputs)

        return reset or len(history) != old_length


def is_dead_length_turn(item: message.HistoryEvent) -> bool:
    return (
        isinstance(item, message.AssistantMessage)
        and item.stop_reason == "length"
        and not any(
            isinstance(part, message.ToolCallPart) or (isinstance(part, message.TextPart) and part.text.strip())
            for part in item.parts
        )
    )


def _signed_prefix_length(history: Sequence[message.HistoryEvent]) -> int:
    # Anthropic and Bedrock replay matching signatures even across user turns.
    return next(
        (
            index + 1
            for index in range(len(history) - 1, -1, -1)
            if isinstance(item := history[index], message.AssistantMessage)
            and any(
                isinstance(part, message.ThinkingSignaturePart)
                and part.signature
                and (part.format in {None, "anthropic"} or "claude" in (part.model_id or "").lower())
                for part in item.parts
            )
        ),
        0,
    )


def _pending_write_folds(
    history: Sequence[message.HistoryEvent], state: ContextHygieneState, work_dir: Path
) -> dict[str, str]:
    pending_calls: dict[str, message.ToolCallPart] = {}
    latest_writes: dict[Path, message.ToolCallPart] = {}
    foldable: dict[str, str] = {}
    foldable_chars = 0

    for item in history[_signed_prefix_length(history) :]:
        if isinstance(item, message.AssistantMessage):
            for part in item.parts:
                if isinstance(part, message.ToolCallPart) and part.tool_name == tools.WRITE:
                    pending_calls[part.call_id] = part
        elif isinstance(item, message.ToolResultMessage):
            call = pending_calls.pop(item.call_id, None)
            if call is None or item.status != "success":
                continue
            try:
                args = json.loads(call.arguments_json)
                if not isinstance(args, dict):
                    continue
                path = args.get("file_path")
                if not isinstance(path, str) or not path:
                    continue
                resolved = resolve_workspace_path(path, work_dir)
            except (ValueError, OSError, RuntimeError):
                continue

            previous = latest_writes.get(resolved)
            latest_writes[resolved] = call
            if previous is None or previous.call_id in state._folded_writes:
                continue
            previous_args = json.loads(previous.arguments_json)
            content = previous_args.get("content")
            if not isinstance(content, str) or len(content) < _MIN_WRITE_CHARS:
                continue
            foldable_chars += len(content)
            previous_args["content"] = _FOLDED_WRITE_CONTENT
            foldable[previous.call_id] = json.dumps(previous_args, ensure_ascii=False, separators=(",", ":"))

    return foldable if foldable_chars >= _WRITE_FOLD_BATCH_CHARS else {}


def project_context_history(
    history: Sequence[message.HistoryEvent], *, state: ContextHygieneState | None = None
) -> list[message.HistoryEvent]:
    """Project a request or a fork prefix using the existing watermark."""
    projected: list[message.HistoryEvent] = []
    signed_prefix_length = _signed_prefix_length(history)
    for index, item in enumerate(history):
        if index < signed_prefix_length:
            projected.append(item)
            continue
        if is_dead_length_turn(item):
            continue
        if state is not None:
            if isinstance(item, message.AssistantMessage):
                parts = [
                    part.model_copy(update={"arguments_json": state._folded_writes[part.call_id]})
                    if isinstance(part, message.ToolCallPart) and part.call_id in state._folded_writes
                    else part
                    for part in item.parts
                ]
                if any(old is not new for old, new in zip(item.parts, parts, strict=True)):
                    item = item.model_copy(update={"parts": parts})
            elif isinstance(item, message.ToolResultMessage) and item.call_id in state._pruned_outputs:
                item = item.model_copy(update={"output_text": state._pruned_outputs[item.call_id]})
        projected.append(item)
    return projected


def _persist_context_edit(session: Session, entry: message.ContextEditEntry) -> None:
    """Append a ContextEditEntry durably when an event loop is active, or in-memory in sync tests."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        session.conversation_history.append(entry)
        # Keep _history_lines aligned with conversation_history so get_llm_history() never raises IndexError.
        if (
            hasattr(session, "_history_lines")
            and hasattr(session, "_line_count")
            and len(session._history_lines) == len(session.conversation_history) - 1
        ):
            session._history_lines.append(session._line_count)
            session._line_count += 1
        return
    session.append_history([entry])


def apply_context_hygiene(session: Session, *, state: ContextHygieneState) -> list[message.HistoryEvent]:
    """Advance the write-fold watermark only when a batch clears the size floor."""
    changed = state._sync(session.conversation_history)
    history = session.get_llm_history()
    if changed:
        batch = _pending_write_folds(history, state, session.work_dir)
        if batch:
            state._folded_writes.update(batch)
            _persist_context_edit(session, message.ContextEditEntry(folded_writes=dict(batch)))
            state.folded_up_to_index = len(session.conversation_history)
            state._sync(session.conversation_history)
    return project_context_history(history, state=state)


def prune_old_offloaded_tool_results(session: Session, *, state: ContextHygieneState) -> int:
    """Commit one pruning batch per compaction boundary and return characters saved."""
    history = apply_context_hygiene(session, state=state)
    if state._pruned_outputs:
        return 0
    protected_from = len(history)
    recent_batches = 0
    for index in range(len(history) - 1, -1, -1):
        item = history[index]
        if isinstance(item, message.AssistantMessage) and any(
            isinstance(part, message.ToolCallPart) for part in item.parts
        ):
            protected_from = index
            recent_batches += 1
            if recent_batches == _RECENT_TOOL_BATCHES:
                break
    if recent_batches < _RECENT_TOOL_BATCHES:
        return 0

    pending: dict[str, str] = {}
    skill_calls: set[str] = set()
    saved = 0
    for item in history:
        if isinstance(item, message.AssistantMessage):
            skill_calls.update(
                part.call_id
                for part in item.parts
                if isinstance(part, message.ToolCallPart) and "skill.md" in part.arguments_json.lower()
            )
    for item in history[_signed_prefix_length(history) : protected_from]:
        if not isinstance(item, message.ToolResultMessage) or not item.call_id:
            continue
        if item.call_id in skill_calls or item.tool_name == tools.READ:
            continue
        if "<skill" in item.output_text.lower():
            continue
        match = _OFFLOAD_HEADER.match(item.output_text)
        if match is None:
            continue
        try:
            if not Path(match[1]).is_file():
                continue
        except OSError:
            continue
        pointer = f"[Full tool output saved to: {match[1]}]"
        if len(pointer) < len(item.output_text):
            saved += len(item.output_text) - len(pointer)
            pending[item.call_id] = pointer

    if saved < _MIN_PRUNE_BATCH_CHARS:
        return 0
    state._pruned_outputs.update(pending)
    _persist_context_edit(session, message.ContextEditEntry(pruned_outputs=dict(pending)))
    state._sync(session.conversation_history)
    return saved
