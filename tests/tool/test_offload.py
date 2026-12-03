# pyright: reportPrivateUsage=false
"""Tests for tool output offload module."""

import tempfile
from dataclasses import replace
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from klaude_code.agent.context_hygiene import (
    ContextHygieneState,
    apply_context_hygiene,
    prune_old_offloaded_tool_results,
)
from klaude_code.const import ProjectPaths, project_key_from_path
from klaude_code.protocol import message, tools
from klaude_code.session import Session
from klaude_code.tool.core.context import TodoContext, ToolContext
from klaude_code.tool.core.offload import (
    HeadTailOffloadStrategy,
    OffloadPolicy,
    OffloadResult,
    ReadToolStrategy,
    get_strategy,
    offload_tool_output,
)


class TestReadToolStrategy:
    """Test ReadToolStrategy - pass-through for Read tool output."""

    def test_never_truncates(self):
        strategy = ReadToolStrategy()
        long_text = "a" * 100000
        result = strategy.process(long_text)
        assert result.was_truncated is False
        assert result.output == long_text


class TestHeadTailOffloadStrategy:
    """Test HeadTailOffloadStrategy for Bash and generic tools."""

    def test_no_truncation_for_short_output(self):
        strategy = HeadTailOffloadStrategy(max_length=100, head_chars=20, tail_chars=20)
        result = strategy.process("short text")
        assert result.was_truncated is False
        assert result.output == "short text"

    def test_truncation_shows_head_and_tail(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            strategy = HeadTailOffloadStrategy(
                max_length=100,
                head_chars=10,
                tail_chars=10,
                offload_dir=tmpdir,
            )
            text = "HEAD_START" + ("x" * 100) + "TAIL_ENDXX"
            result = strategy.process(text)

            assert result.was_truncated is True
            assert "HEAD_START" in result.output
            assert "TAIL_ENDXX" in result.output
            assert "omitted" in result.output

    def test_truncation_saves_file_on_threshold(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            strategy = HeadTailOffloadStrategy(
                max_length=100,
                head_chars=10,
                tail_chars=10,
                offload_dir=tmpdir,
                policy=OffloadPolicy.ON_THRESHOLD,
            )
            text = "a" * 200
            tool_call = message.ToolCallPart(call_id="test_call_123", tool_name="TestTool", arguments_json="{}")
            result = strategy.process(text, tool_call)

            assert result.was_truncated is True
            assert result.offloaded_path is not None
            assert Path(result.offloaded_path).exists()
            saved_content = Path(result.offloaded_path).read_text()
            assert saved_content == text

    def test_no_offload_when_policy_never(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            strategy = HeadTailOffloadStrategy(
                max_length=100,
                head_chars=10,
                tail_chars=10,
                offload_dir=tmpdir,
                policy=OffloadPolicy.NEVER,
            )
            text = "a" * 200
            result = strategy.process(text)

            assert result.was_truncated is True
            assert result.offloaded_path is None

    def test_result_fields(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            strategy = HeadTailOffloadStrategy(
                max_length=50,
                head_chars=10,
                tail_chars=10,
                offload_dir=tmpdir,
            )
            text = "a" * 100
            result = strategy.process(text)

            assert result.original_length == 100
            assert result.truncated_chars == 100 - 10 - 10


class TestStrategyRegistry:
    """Test strategy selection via get_strategy."""

    def test_read_tool_gets_read_strategy(self):
        strategy = get_strategy(tools.READ)
        assert isinstance(strategy, ReadToolStrategy)

    def test_web_fetch_gets_default_strategy(self):
        strategy = get_strategy(tools.WEB_FETCH)
        assert isinstance(strategy, HeadTailOffloadStrategy)

    def test_bash_gets_head_tail_strategy(self):
        strategy = get_strategy(tools.BASH)
        assert isinstance(strategy, HeadTailOffloadStrategy)

    def test_unknown_tool_gets_default(self):
        strategy = get_strategy("UnknownTool")
        assert isinstance(strategy, HeadTailOffloadStrategy)

    def test_none_gets_default(self):
        strategy = get_strategy(None)
        assert isinstance(strategy, HeadTailOffloadStrategy)


class TestOffloadToolOutput:
    """Test main entry point offload_tool_output."""

    def test_read_tool_not_truncated(self):
        tool_call = message.ToolCallPart(call_id="test_id", tool_name=tools.READ, arguments_json="{}")
        long_text = "a" * 100000
        result = offload_tool_output(long_text, tool_call)
        assert result.was_truncated is False
        assert result.output == long_text

    def test_bash_tool_truncated_and_offloaded(self):
        tool_call = message.ToolCallPart(call_id="test_id", tool_name=tools.BASH, arguments_json="{}")
        long_text = "a" * 100000
        result = offload_tool_output(long_text, tool_call)
        assert result.was_truncated is True
        assert result.offloaded_path is not None

    def test_web_fetch_uses_default_strategy(self):
        tool_call = message.ToolCallPart(
            call_id="test_id",
            tool_name=tools.WEB_FETCH,
            arguments_json='{"url": "https://example.com"}',
        )
        short_text = "small content"
        result = offload_tool_output(short_text, tool_call)
        # WebFetch now uses default strategy (ON_THRESHOLD), so short text is not offloaded
        assert result.was_truncated is False
        assert result.offloaded_path is None


class TestOffloadResult:
    """Test OffloadResult dataclass."""

    def test_default_values(self):
        result = OffloadResult(output="test", was_truncated=False)
        assert result.offloaded_path is None
        assert result.original_length == 0
        assert result.truncated_chars == 0

    def test_all_fields(self):
        result = OffloadResult(
            output="truncated",
            was_truncated=True,
            offloaded_path="/tmp/file.txt",
            original_length=1000,
            truncated_chars=500,
        )
        assert result.output == "truncated"
        assert result.was_truncated is True
        assert result.offloaded_path == "/tmp/file.txt"
        assert result.original_length == 1000
        assert result.truncated_chars == 500


def _session_context(work_dir: Path) -> ToolContext:
    return ToolContext(
        session_id="session",
        work_dir=work_dir,
        file_tracker={},
        todo_context=TodoContext(lambda: [], lambda _: None),
    )


def test_session_offload_persists_unique_full_outputs_and_accepts_pruning(tmp_path: Path, isolated_home: Path) -> None:
    context = _session_context(tmp_path)
    strategy = HeadTailOffloadStrategy(offload_dir=str(tmp_path / "fallback"))
    call = message.ToolCallPart(call_id="long-output", tool_name=tools.BASH, arguments_json="{}")
    output = "head" + "x" * 45_000 + "tail"
    first = strategy.process(output, call, context=context)
    second = strategy.process(output, call, context=context)

    assert first.offloaded_path and second.offloaded_path
    session_dir = ProjectPaths(project_key_from_path(tmp_path)).session_dir(context.session_id)
    assert session_dir.is_relative_to(isolated_home)
    assert Path(first.offloaded_path).parent == Path(second.offloaded_path).parent == session_dir / "tool_outputs"
    assert first.offloaded_path != second.offloaded_path
    assert Path(first.offloaded_path).read_text() == Path(second.offloaded_path).read_text() == output
    assert not (tmp_path / "fallback").exists()

    session = Session(work_dir=tmp_path, id=context.session_id)
    for index, text in enumerate([first.output, "recent", "latest"]):
        batch_call = call.model_copy(update={"call_id": str(index)})
        session.conversation_history.extend(
            [
                message.AssistantMessage(parts=[batch_call]),
                message.ToolResultMessage(
                    call_id=batch_call.call_id, tool_name=tools.BASH, status="success", output_text=text
                ),
            ]
        )
    state = ContextHygieneState()
    assert prune_old_offloaded_tool_results(session, state=state) > 16_000
    projected = apply_context_hygiene(session, state=state)
    assert [item.output_text for item in projected if isinstance(item, message.ToolResultMessage)] == [
        f"[Full tool output saved to: {first.offloaded_path}]",
        "recent",
        "latest",
    ]


@pytest.mark.parametrize("session_id", ["session", ""])
@pytest.mark.parametrize("fallback_fails", [False, True])
def test_offload_falls_back_when_session_is_missing_or_unwritable(
    tmp_path: Path, session_id: str, fallback_fails: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = replace(_session_context(tmp_path), session_id=session_id)
    fallback = tmp_path / "fallback"
    write_text = Path.write_text

    def write(path: Path, data: str, **kwargs: str) -> int:
        if path.parent.name == "tool_outputs" or fallback_fails:
            raise PermissionError(path)
        return write_text(path, data, **kwargs)

    monkeypatch.setattr(Path, "write_text", write)
    strategy = HeadTailOffloadStrategy(max_length=100, head_chars=20, tail_chars=20, offload_dir=str(fallback))
    output = "HEAD" + "x" * 200 + "TAIL"
    result = strategy.process(output, context=context)

    assert result.was_truncated and "HEAD" in result.output and "TAIL" in result.output
    if fallback_fails:
        assert result.offloaded_path is None
        assert "Full output saved to:" not in result.output
    else:
        assert result.offloaded_path
        assert Path(result.offloaded_path).parent == fallback
        assert Path(result.offloaded_path).read_text() == output


# ============================================================================
# Property-based tests
# ============================================================================


@given(
    text=st.text(st.characters(blacklist_categories=("Cs",)), min_size=0, max_size=5000),
    max_length=st.integers(min_value=100, max_value=1000),
)
@settings(max_examples=100, deadline=None)
def test_head_tail_truncation_preserves_bounds(text: str, max_length: int) -> None:
    """Property: truncated output respects head/tail bounds (char-based)."""
    head_chars = max_length // 4
    tail_chars = max_length // 4
    # Set max_lines very high to only test char-based truncation
    strategy = HeadTailOffloadStrategy(
        max_length=max_length, head_chars=head_chars, tail_chars=tail_chars, max_lines=100000
    )
    result = strategy.process(text)

    if len(text) <= max_length:
        assert not result.was_truncated
        assert result.output == text
    else:
        assert result.was_truncated
        assert text[:head_chars] in result.output
        assert text[-tail_chars:] in result.output
