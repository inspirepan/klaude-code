import json
from pathlib import Path

from klaude_code.agent.context_hygiene import (
    ContextHygieneState,
    apply_context_hygiene,
    project_context_history,
    prune_old_offloaded_tool_results,
)
from klaude_code.llm.anthropic.input import convert_history_to_input
from klaude_code.protocol import message, tools
from klaude_code.session import Session
from klaude_code.tool.core.offload import HeadTailOffloadStrategy


def _batch(
    call: message.ToolCallPart, output: str, *, status: message.ToolStatus = "success"
) -> list[message.HistoryEvent]:
    return [
        message.AssistantMessage(role="assistant", parts=[call]),
        message.ToolResultMessage(call_id=call.call_id, tool_name=call.tool_name, status=status, output_text=output),
    ]


def _write(
    call_id: str, path: str, chars: int, *, status: message.ToolStatus = "success"
) -> list[message.HistoryEvent]:
    return _batch(
        message.ToolCallPart(
            call_id=call_id,
            tool_name=tools.WRITE,
            arguments_json=json.dumps({"file_path": path, "content": "x" * chars}),
        ),
        "written",
        status=status,
    )


def _arguments(history: list[message.HistoryEvent]) -> dict[str, dict[str, str]]:
    return {
        part.call_id: json.loads(part.arguments_json)
        for item in history
        if isinstance(item, message.AssistantMessage)
        for part in item.parts
        if isinstance(part, message.ToolCallPart)
    }


def _tool_outputs(history: list[message.HistoryEvent]) -> dict[str, str]:
    return {item.call_id: item.output_text for item in history if isinstance(item, message.ToolResultMessage)}


def test_defunct_length_turns_are_omitted_only_in_request_view(tmp_path: Path) -> None:
    incomplete = message.AssistantMessage(parts=[], stop_reason="length")
    thinking_only = message.AssistantMessage(
        parts=[message.ThinkingTextPart(text="planning"), message.TextPart(text="  ")], stop_reason="length"
    )
    visible = message.AssistantMessage(parts=[message.TextPart(text="partial answer")], stop_reason="length")
    tool_turn = message.AssistantMessage(
        parts=[message.ToolCallPart(call_id="c", tool_name=tools.BASH, arguments_json="{}")], stop_reason="length"
    )
    other_reason = message.AssistantMessage(parts=[], stop_reason="stop")
    raw: list[message.HistoryEvent] = [incomplete, thinking_only, visible, tool_turn, other_reason]
    session = Session(work_dir=tmp_path, conversation_history=raw)

    projected = apply_context_hygiene(session, state=ContextHygieneState())

    assert [item for item in projected if isinstance(item, message.AssistantMessage)] == [
        visible,
        tool_turn,
        other_reason,
    ]
    assert session.conversation_history == raw


def test_write_inputs_fold_only_after_a_batch_of_confirmed_overwrites(tmp_path: Path) -> None:
    state = ContextHygieneState()
    (tmp_path / "alias").symlink_to(tmp_path / "target")
    session = Session(
        work_dir=tmp_path,
        conversation_history=[
            *_write("original-a", "alias", 22_000),
            *_write("original-b", "b", 18_000),
            *_write("untouched", "c", 45_000),
            *_write("small", "small", 1_999),
        ],
    )
    before = apply_context_hygiene(session, state=state)
    session.conversation_history.extend(
        [
            *_write("saved-a", str(tmp_path / "target"), 40_000),
            *_write("failed-b", "./b", 1, status="error"),
            *_write("pending-c", "c", 1)[:1],
            *_write("new-small", "small", 5),
        ]
    )
    under_floor = apply_context_hygiene(session, state=state)
    assert under_floor[: len(before)] == before
    assert state.folded_up_to_index == 0

    session.conversation_history.extend(_write("saved-b", "./b", 1))
    projected = apply_context_hygiene(session, state=state)
    arguments = _arguments(projected)
    assert arguments["original-a"]["file_path"] == "alias"
    assert arguments["original-b"]["file_path"] == "b"
    assert len(arguments["original-a"]["content"]) < 100
    assert len(arguments["original-b"]["content"]) < 100
    assert len(arguments["saved-a"]["content"]) == 40_000
    assert len(arguments["untouched"]["content"]) == 45_000
    assert len(arguments["small"]["content"]) == 1_999
    assert len(_arguments(session.conversation_history)["original-a"]["content"]) == 22_000
    assert state.folded_up_to_index == len(session.conversation_history)

    prefix = session.get_llm_history(until_index=2)
    assert _arguments(project_context_history(prefix, state=state))["original-a"] == arguments["original-a"]
    session.conversation_history.extend(_write("newest-a", "target", 2))
    projected = apply_context_hygiene(session, state=state)
    assert len(_arguments(projected)["saved-a"]["content"]) < 100
    assert state.folded_up_to_index == len(session.conversation_history)


def test_write_watermark_resets_on_compaction_and_rewind(tmp_path: Path) -> None:
    first = _write("first", "file", 40_000)
    second = _write("second", "file", 1)
    session = Session(work_dir=tmp_path, conversation_history=[*first, *second])
    state = ContextHygieneState()
    assert len(_arguments(apply_context_hygiene(session, state=state))["first"]["content"]) < 100

    session.conversation_history = first.copy()
    assert len(_arguments(apply_context_hygiene(session, state=state))["first"]["content"]) == 40_000
    assert state.folded_up_to_index == 0
    session.conversation_history.extend(second)
    apply_context_hygiene(session, state=state)

    session.conversation_history.append(message.CompactionEntry(summary="summary", first_kept_index=len(first)))
    projected = apply_context_hygiene(session, state=state)
    assert set(_arguments(projected)) == {"second"}
    assert state.folded_up_to_index == 0


def test_pruning_batches_offloaded_outputs_without_losing_recent_results_or_skills(tmp_path: Path) -> None:
    strategy = HeadTailOffloadStrategy(max_length=12_000, head_chars=4_500, tail_chars=4_500, offload_dir=str(tmp_path))
    offloaded = strategy.process("z" * 25_000)
    assert offloaded.offloaded_path is not None
    assert Path(offloaded.offloaded_path).read_text() == "z" * 25_000

    def batch(call_id: str, output: str = offloaded.output, command: str = "search") -> list[message.HistoryEvent]:
        call = message.ToolCallPart(
            call_id=call_id, tool_name=tools.BASH, arguments_json=json.dumps({"command": command})
        )
        return _batch(call, output)

    session = Session(
        work_dir=tmp_path,
        conversation_history=[
            *batch("skill", command="cat skill/SKILL.md"),
            *batch("inline", output="n" * 25_000),
            *batch("missing", output=offloaded.output.replace(offloaded.offloaded_path, str(tmp_path / "gone.log"))),
            *batch("first"),
            *batch("second"),
            *batch("third"),
        ],
    )
    state = ContextHygieneState()
    assert prune_old_offloaded_tool_results(session, state=state) == 0
    assert _tool_outputs(apply_context_hygiene(session, state=state))["first"] == offloaded.output

    session.conversation_history.extend(batch("fourth"))
    assert prune_old_offloaded_tool_results(session, state=state) >= 16_000
    projected = _tool_outputs(apply_context_hygiene(session, state=state))
    assert set(projected) == {"skill", "inline", "missing", "first", "second", "third", "fourth"}
    assert projected["first"] == projected["second"] == f"[Full tool output saved to: {offloaded.offloaded_path}]"
    assert projected["third"] == projected["fourth"] == projected["skill"] == offloaded.output
    assert projected["inline"] == "n" * 25_000
    assert "gone.log" in projected["missing"] and len(projected["missing"]) > 9_000
    assert _tool_outputs(session.conversation_history)["first"] == offloaded.output
    assert prune_old_offloaded_tool_results(session, state=state) == 0
    session.conversation_history.extend([*batch("fifth"), *batch("sixth")])
    assert prune_old_offloaded_tool_results(session, state=state) == 0
    assert _tool_outputs(apply_context_hygiene(session, state=state))["third"] == offloaded.output


def test_context_hygiene_preserves_prefix_of_replayed_sonnet_signature(tmp_path: Path) -> None:
    model = "claude-sonnet-4-5"
    offloaded = HeadTailOffloadStrategy(
        max_length=22_000, head_chars=9_000, tail_chars=9_000, offload_dir=str(tmp_path)
    ).process("z" * 40_000)
    older_tool = _batch(
        message.ToolCallPart(call_id="offloaded", tool_name=tools.BASH, arguments_json="{}"), offloaded.output
    )
    signed_tool = _write("replacement", "file", 1)
    assistant = signed_tool[0]
    assert isinstance(assistant, message.AssistantMessage)
    assistant.parts[:0] = [
        message.ThinkingTextPart(text="signed reasoning", model_id=model),
        message.ThinkingSignaturePart(signature="sonnet-signature", model_id=model, format="anthropic"),
    ]
    session = Session(
        work_dir=tmp_path,
        conversation_history=[
            message.UserMessage(parts=message.text_parts_from_str("edit the file")),
            *_write("original", "file", 40_000),
            *older_tool,
            *signed_tool,
            *_write("latest", "file", 1),
        ],
    )
    state = ContextHygieneState()
    assert prune_old_offloaded_tool_results(session, state=state) == 0
    projected = apply_context_hygiene(session, state=state)
    assert len(_arguments(projected)["original"]["content"]) == 40_000
    assert _tool_outputs(projected)["offloaded"] == offloaded.output
    wire = convert_history_to_input([item for item in projected if isinstance(item, message.Message)], model_name=model)
    assert any(
        isinstance(block, dict) and block.get("signature") == "sonnet-signature"
        for item in wire
        for block in item["content"]
    )
