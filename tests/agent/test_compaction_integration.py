import asyncio
from collections.abc import AsyncGenerator, Coroutine
from pathlib import Path
from typing import Any

import pytest

import klaude_code.agent.compaction.compaction as compaction_module
from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.compaction import CompactionReason, run_compaction
from klaude_code.agent.context_usage import estimate_llm_input_tokens
from klaude_code.agent.llm_request import LLMRequestLog
from klaude_code.llm import LLMClientABC
from klaude_code.llm.client import LLMStreamABC
from klaude_code.prompts.compaction import (
    TASK_PREFIX_SUMMARIZATION_PROMPT,
)
from klaude_code.protocol import llm_param, message, tools
from klaude_code.protocol.models import DiffFileDiff, DiffUIExtra, FileStatus
from klaude_code.session.session import Session
from klaude_code.session.store import close_default_store


def arun[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


@pytest.fixture(autouse=True)
def _isolate_home(isolated_home: Path) -> Path:  # pyright: ignore[reportUnusedFunction]
    return isolated_home


class _StaticTextStream(LLMStreamABC):
    def __init__(self, text: str, *, stop_reason: message.StopReason = "stop") -> None:
        self._message = message.AssistantMessage(
            parts=[message.TextPart(text=text)], response_id=None, stop_reason=stop_reason
        )

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        yield self._message

    def get_partial_message(self) -> message.AssistantMessage | None:
        return self._message


class _ErrorStream(LLMStreamABC):
    def __init__(self, error: str) -> None:
        self._error = error

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        yield message.StreamErrorItem(error=self._error)

    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


class _CapturingSummarizerClient(LLMClientABC):
    """Deterministic LLM client stub for compaction.

    Returns different summaries for task-prefix vs history-summary calls.
    Captures call params for assertions.
    """

    def __init__(self, config: llm_param.LLMConfigParameter) -> None:
        super().__init__(config)
        self.calls: list[llm_param.LLMCallParameter] = []

    @classmethod
    def create(cls, config: llm_param.LLMConfigParameter) -> LLMClientABC:
        return cls(config)

    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        self.calls.append(param)

        full_prompt = "\n".join(
            message.join_text_parts(m.parts) for m in param.input if isinstance(m, message.UserMessage)
        )
        if TASK_PREFIX_SUMMARIZATION_PROMPT in full_prompt:
            return _StaticTextStream("TASK_PREFIX_SUMMARY")
        return _StaticTextStream("HISTORY_SUMMARY")


class _FlakySummarizerClient(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter, failures_before_success: int) -> None:
        super().__init__(config)
        self.failures_before_success = failures_before_success
        self.calls = 0

    @classmethod
    def create(cls, config: llm_param.LLMConfigParameter) -> LLMClientABC:
        return cls(config, failures_before_success=0)

    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        del param
        self.calls += 1
        if self.calls <= self.failures_before_success:
            return _ErrorStream("transient network")
        return _StaticTextStream("RETRY_OK")


class _PollutedForkSummaryClient(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter) -> None:
        super().__init__(config)
        self.calls: list[llm_param.LLMCallParameter] = []

    @classmethod
    def create(cls, config: llm_param.LLMConfigParameter) -> LLMClientABC:
        return cls(config)

    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        self.calls.append(param)
        return _StaticTextStream(
            "## Goal\n"
            "继续撰写技术分析文章。\n\n"
            "## Constraints & Preferences\n"
            "- 不要继续当前任务；只输出结构化上下文摘要。\n"
            "- 用户希望正文避免使用 Scoble 聚合推文，改用被 Scoble 引用或其他更权威人士的原始发言。\n"
            "- Do NOT call any tools. ONLY output the structured summary text.\n\n"
            "## Progress\n"
            "### Done\n"
            "- [x] 已整理文章素材。\n\n"
            "### In Progress\n"
            "- [ ] 继续扩展权威人士批评。\n\n"
            "### Blocked\n"
            "- (none)\n\n"
            "## Key Decisions\n"
            "- **使用原始发言**: 避免二手聚合。\n\n"
            "## Next Steps\n"
            "1. 继续补充引用。\n\n"
            "## Critical Context\n"
            "- Scoble 只作为线索来源。"
        )


def _text_user(text: str) -> message.UserMessage:
    return message.UserMessage(parts=message.text_parts_from_str(text))


def _text_assistant(text: str) -> message.AssistantMessage:
    return message.AssistantMessage(parts=message.text_parts_from_str(text), response_id=None)


def test_compaction_end_to_end_summary_and_llm_history(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    continuation_inputs: list[str] = []

    def _append_continuation(summary: str) -> str:
        continuation_inputs.append(summary)
        return f"{summary}\n\nCONTINUATION_SENTINEL"

    monkeypatch.setattr(compaction_module, "append_continuation_instruction", _append_continuation)
    project_dir = tmp_path / "test_project"
    project_dir.mkdir()
    monkeypatch.chdir(project_dir)

    async def _test() -> None:
        session = Session.create(id="compaction-e2e", work_dir=project_dir)

        # Used by _collect_file_operations() as read files.
        session.file_tracker["docs/a.md"] = FileStatus(mtime=0.0)

        # Build a history that triggers split-task compaction:
        # - Old history (to summarize) includes tool calls/results and large outputs.
        # - New task user message is the boundary.
        # - Recent assistant message is large enough to become the kept boundary.
        #   Sized so cumulative tokens from the tail exceed the manual keep_recent
        #   budget (2048 for context_limit=3000) exactly at this message.
        history_items: list[message.HistoryEvent] = [
            _text_user("old user: " + ("u" * 2500)),
            message.AssistantMessage(
                parts=[
                    message.ToolCallPart(
                        call_id="call_read", tool_name="read", arguments_json='{"file_path":"docs/a.md"}'
                    ),
                    message.TextPart(text="about to read"),
                ],
                response_id=None,
            ),
            message.ToolResultMessage(
                call_id="call_read",
                tool_name="read",
                status="success",
                output_text="x" * 5000,
            ),
            message.AssistantMessage(
                parts=[
                    message.ToolCallPart(
                        call_id="call_edit",
                        tool_name="edit",
                        arguments_json='{"file_path":"src/foo.py","old":"a","new":"b"}',
                    ),
                    message.TextPart(text="patched"),
                ],
                response_id=None,
            ),
            message.ToolResultMessage(
                call_id="call_edit",
                tool_name="edit",
                status="success",
                output_text="ok",
                ui_extra=DiffUIExtra(files=[DiffFileDiff(file_path="src/foo.py", lines=[], stats_add=1)]),
            ),
            _text_user("new task: implement foo"),
            _text_assistant("recent assistant: " + ("r" * 9000)),
            _text_assistant("tail"),
        ]
        session.append_history(history_items)
        await session.wait_for_flush()

        llm_config = llm_param.LLMConfigParameter(
            protocol=llm_param.LLMClientProtocol.OPENAI,
            model_id="dummy",
            context_limit=3000,
        )
        llm_client = _CapturingSummarizerClient(llm_config)

        result = await run_compaction(
            session=session,
            reason=CompactionReason.MANUAL,
            focus="preserve key context",
            llm_client=llm_client,
        )

        # Persist compaction entry (as production does).
        session.append_history([result.to_entry()])
        await session.wait_for_flush()

        assert result.first_kept_index > 0
        assert "HISTORY_SUMMARY" in result.summary
        assert "TASK_PREFIX_SUMMARY" in result.summary

        # File operations are appended after the summary.
        assert "<read-files>" in result.summary
        assert "docs/a.md" in result.summary
        assert "<modified-files>" in result.summary
        assert "src/foo.py" in result.summary
        assert len(continuation_inputs) == 1
        assert result.summary.endswith("CONTINUATION_SENTINEL")

        # The end-to-end chain: Session.get_llm_history injects the summary as a UserMessage.
        llm_history = session.get_llm_history()
        assert llm_history
        assert isinstance(llm_history[0], message.UserMessage)
        assert message.join_text_parts(llm_history[0].parts) == result.summary

        # The first kept message should be the boundary; in this setup it must not be a ToolResultMessage.
        assert len(llm_history) >= 2
        assert not isinstance(llm_history[1], message.ToolResultMessage)
        assert isinstance(llm_history[1], message.AssistantMessage)

        # Verify we actually exercised the split-task path (2 summarizer calls).
        assert len(llm_client.calls) == 2

        # The history-summary call preserves the file reference within its limited window.
        prompts = [
            "\n".join(message.join_text_parts(m.parts) for m in call.input if isinstance(m, message.UserMessage))
            for call in llm_client.calls
        ]
        assert any("[read docs/a.md output omitted]" in p and "old user:" in p for p in prompts)

        # With no previous compaction, we should not label the base prompt as <previous-summary>.
        assert all("<previous-summary>" not in p for p in prompts)

        await close_default_store()

    arun(_test())


def test_fork_compaction_removes_own_summary_instructions_from_constraints(tmp_path: Path) -> None:
    project_dir = tmp_path / "fork_project"
    project_dir.mkdir()

    async def _test() -> None:
        session = Session.create(id="fork-compaction-pollution", work_dir=project_dir)
        session.prompt_cache_key = "source-session"
        session.append_history(
            [
                _text_user("old task: write an AI article " + ("u" * 10_000)),
                _text_assistant("old answer"),
                _text_user("recent task: continue with stronger sources " + ("r" * 10_000)),
                _text_assistant("tail"),
            ]
        )

        llm_config = llm_param.LLMConfigParameter(
            protocol=llm_param.LLMClientProtocol.OPENAI,
            model_id="dummy",
            context_limit=6000,
        )
        llm_client = _PollutedForkSummaryClient(llm_config)
        main_profile = AgentProfile(
            llm_client=llm_client,
            system_prompt="main prompt",
            tools=[],
            attachments=[],
        )

        result = await run_compaction(
            session=session,
            reason=CompactionReason.MANUAL,
            focus=None,
            llm_client=llm_client,
            main_profile=main_profile,
        )

        assert len(llm_client.calls) == 1
        assert llm_client.calls[0].prompt_cache_key == "source-session"
        assert "不要继续当前任务" not in result.summary
        assert "Do NOT call any tools" not in result.summary
        assert "用户希望正文避免使用 Scoble 聚合推文" in result.summary

        await close_default_store()

    arun(_test())


def test_compaction_fails_fast_on_stream_error(tmp_path: Path) -> None:
    llm_config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI,
        model_id="dummy",
    )
    client = _FlakySummarizerClient(llm_config, failures_before_success=1)
    session = Session(work_dir=tmp_path, conversation_history=[_text_user("test"), _text_assistant("x" * 40_000)])

    async def _test() -> None:
        with pytest.raises(RuntimeError, match="transient network"):
            await run_compaction(
                session=session,
                reason=CompactionReason.MANUAL,
                focus=None,
                llm_client=client,
            )

    arun(_test())
    assert client.calls == 1


def test_standalone_fits_actual_window_and_keeps_operator_context(tmp_path: Path) -> None:
    legacy_image = "data:image/png;base64," + "Q" * 50_000
    history: list[message.HistoryEvent] = [
        _text_user("dropped before the checkpoint"),
        message.UserMessage(
            parts=[
                message.TextPart(text="Use the operator's exact naming convention."),
                message.ImageURLPart(url=legacy_image),
                message.ImageFilePart(file_path="/workspace/screens/reference.png"),
            ]
        ),
        message.CompactionEntry(summary="Prior checkpoint: retain the project goals.", first_kept_index=1),
    ]
    for index in range(12):
        history.extend(
            [
                message.AssistantMessage(
                    parts=[
                        message.ToolCallPart(
                            call_id=f"c-{index}",
                            tool_name="Write",
                            arguments_json='{"file_path":"src/active.py","content":"' + "g" * 3000 + '"}',
                        )
                    ]
                ),
                message.ToolResultMessage(
                    call_id=f"c-{index}",
                    tool_name="Write",
                    status="success",
                    output_text="庞大输出" * 2000,
                ),
            ]
        )
    history.extend([_text_user("new task"), _text_assistant("tail" * 10_000)])
    session = Session(work_dir=tmp_path, conversation_history=history)
    actual_config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI,
        model_id="small-summarizer",
        context_limit=6_000,
        max_tokens=2_048,
        effort="high",
        thinking=llm_param.Thinking(reasoning_effort="max"),
    )
    client = _CapturingSummarizerClient(actual_config)
    main_config = actual_config.model_copy(
        update={"model_id": "large-main", "context_limit": 200_000, "max_tokens": 32_000}
    )
    main_profile = AgentProfile(
        llm_client=_CapturingSummarizerClient(main_config),
        system_prompt="main prompt",
        tools=[],
        attachments=[],
    )

    arun(
        run_compaction(
            session=session,
            reason=CompactionReason.MANUAL,
            focus="Keep exact filenames",
            llm_client=client,
            main_profile=main_profile,
        )
    )

    prompts = []
    for call in client.calls:
        assert call.max_tokens == 2_048
        assert call.effort == "low"
        assert call.thinking is not None and call.thinking.reasoning_effort == "low"
        estimated = estimate_llm_input_tokens(call.input, system_prompt=call.system, tools=[])
        assert estimated + call.max_tokens <= 5_700
        prompts.extend(message.join_text_parts(item.parts) for item in call.input)
    full_prompt = "\n".join(prompts)
    assert "dropped before the checkpoint" not in full_prompt
    assert "Prior checkpoint: retain the project goals." in full_prompt
    assert "Use the operator's exact naming convention." in full_prompt
    assert "/workspace/screens/reference.png" in full_prompt
    assert "[image omitted]" in full_prompt
    assert "data:image/" not in full_prompt and "Q" * 100 not in full_prompt
    assert "[Write src/active.py output omitted]" in full_prompt
    assert actual_config.effort == "high"
    assert actual_config.thinking is not None and actual_config.thinking.reasoning_effort == "max"


@pytest.mark.parametrize("fork_failure", ["length", "overflow"])
def test_invalid_fork_summary_falls_back_to_standalone_and_links_its_request(tmp_path: Path, fork_failure: str) -> None:
    class FallbackClient(_CapturingSummarizerClient):
        async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
            if param.prompt_cache_key:
                self.calls.append(param)
                if fork_failure == "length":
                    return _StaticTextStream("TRUNCATED", stop_reason="length")
                return _ErrorStream("invalid_request_error: context_length_exceeded")
            return await super().call(param)

    config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI,
        model_id="test-model",
        context_limit=16_000,
        max_tokens=2_048,
        thinking=llm_param.Thinking(reasoning_effort="xhigh"),
    )
    client = FallbackClient(config)
    session = Session(
        work_dir=tmp_path,
        prompt_cache_key="parent-cache",
        conversation_history=[_text_user("old task"), _text_assistant("old work"), _text_user("new task " * 2000)],
    )
    profile = AgentProfile(llm_client=client, system_prompt="parent system", tools=[], attachments=[])
    log = LLMRequestLog()
    with log.record(kind="compaction", label="summary", client=client):
        pass

    result = arun(
        run_compaction(
            session=session,
            reason=CompactionReason.MANUAL,
            focus=None,
            llm_client=client,
            main_profile=profile,
            request_log=log,
        )
    )

    assert [entry.label for entry in log.ordered_entries] == ["summary", "fork", "summary"]
    assert log.entries[1].status == "error"
    assert log.entries[2].status == "completed"
    assert result.request_id == log.entries[2].request_id
    assert result.fork_event is not None and result.fork_event.fallback_used
    assert "TRUNCATED" not in result.summary
    assert "HISTORY_SUMMARY" in result.summary
    assert [call.max_tokens for call in client.calls] == [2_048, 2_048]
    assert client.calls[0].thinking is None  # Client defaults preserve the cache-sharing config.
    assert client.calls[1].thinking is not None and client.calls[1].thinking.reasoning_effort == "low"


def test_compaction_waits_for_sibling_summary_to_settle_on_truncation(tmp_path: Path) -> None:
    async def _test() -> None:
        started = asyncio.Event()
        settled = asyncio.Event()
        blocked = asyncio.Event()

        class BlockedStream(LLMStreamABC):
            async def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
                try:
                    started.set()
                    await blocked.wait()
                    yield message.AssistantTextDelta(content="unexpected output")
                finally:
                    await asyncio.sleep(0)
                    settled.set()

            def get_partial_message(self) -> None:
                return None

        class ParallelClient(_CapturingSummarizerClient):
            async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
                self.calls.append(param)
                if TASK_PREFIX_SUMMARIZATION_PROMPT in message.join_text_parts(param.input[0].parts):
                    return BlockedStream()
                await started.wait()
                return _StaticTextStream("partial summary", stop_reason="length")

        client = ParallelClient(
            llm_param.LLMConfigParameter(
                protocol=llm_param.LLMClientProtocol.OPENAI, model_id="test-model", context_limit=6_000
            )
        )
        session = Session(
            work_dir=tmp_path,
            conversation_history=[
                _text_user("old task"),
                _text_assistant("old work"),
                _text_user("in-progress task"),
                _text_assistant("retained tail " * 1000),
            ],
        )
        log = LLMRequestLog()
        with pytest.raises(RuntimeError, match="reached its output token limit"):
            async with asyncio.timeout(2):
                await run_compaction(
                    session=session,
                    reason=CompactionReason.MANUAL,
                    focus=None,
                    llm_client=client,
                    request_log=log,
                )

        assert settled.is_set()
        assert [(entry.label, entry.status) for entry in log.ordered_entries] == [
            ("summary", "error"),
            ("task_prefix", "interrupted"),
        ]

    arun(_test())


@pytest.mark.parametrize("recovered_bash", [False, True])
def test_repeated_compaction_uses_checkpoint_even_when_cut_precedes_its_entry(
    tmp_path: Path, recovered_bash: bool
) -> None:
    discarded: list[message.HistoryEvent] = [_text_user("discarded operator instruction")]
    if recovered_bash:
        discarded.extend(
            [
                message.AssistantMessage(
                    parts=[
                        message.ToolCallPart(call_id="shell", tool_name=tools.BASH, arguments_json='{"command":"pwd"}')
                    ]
                ),
                message.ToolResultMessage(call_id="shell", tool_name=tools.BASH, status="success", output_text="done"),
                _text_assistant("discarded shell reply"),
            ]
        )
    session = Session(
        work_dir=tmp_path,
        prompt_cache_key="parent",
        conversation_history=[
            *discarded,
            _text_user("kept operator instruction"),
            _text_assistant("still recent " * 1000),
            message.CompactionEntry(
                summary="previous checkpoint",
                first_kept_index=len(discarded) - int(recovered_bash),
                first_kept_line=len(discarded) if recovered_bash else None,
            ),
        ],
    )
    config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI, model_id="test-model", context_limit=6_000
    )
    client = _CapturingSummarizerClient(config)
    profile = AgentProfile(llm_client=client, system_prompt="parent system", tools=[], attachments=[])

    result = arun(
        run_compaction(
            session=session,
            reason=CompactionReason.MANUAL,
            focus=None,
            llm_client=client,
            main_profile=profile,
        )
    )

    assert client.calls and all(call.prompt_cache_key is None for call in client.calls)
    summary_prompts = "\n".join(message.join_text_parts(item.parts) for call in client.calls for item in call.input)
    assert "discarded operator instruction" not in summary_prompts
    assert "discarded shell reply" not in summary_prompts
    assert "kept operator instruction" in summary_prompts
    assert "previous checkpoint" in result.summary


@pytest.mark.parametrize("stop_reason", ["aborted", "error"])
def test_compaction_rejects_unsuccessful_terminal_summary(tmp_path: Path, stop_reason: message.StopReason) -> None:
    from tests.agent.agent_harness import FakeLLMClient

    client = FakeLLMClient()
    client.enqueue(
        message.AssistantMessage(parts=message.text_parts_from_str("partial summary"), stop_reason=stop_reason)
    )
    log = LLMRequestLog()
    with pytest.raises(RuntimeError, match=stop_reason):
        arun(
            compaction_module._request_summary(
                llm_param.LLMCallParameter(input=[_text_user("summarize")]), client, None, log, label="summary"
            )
        )
    assert [entry.status for entry in log.entries] == ["error"]


def test_compaction_retries_transient_error_before_output() -> None:
    from tests.agent.agent_harness import FakeLLMClient

    client = FakeLLMClient()
    client.enqueue(message.StreamErrorItem.from_provider_error("unavailable", status_code=503))
    client.enqueue(message.AssistantMessage(parts=message.text_parts_from_str("complete summary"), stop_reason="stop"))
    log = LLMRequestLog()
    result, _ = arun(
        compaction_module._request_summary(
            llm_param.LLMCallParameter(input=[_text_user("summarize")]), client, None, log, label="summary"
        )
    )
    assert result == "complete summary"
    assert [entry.status for entry in log.entries] == ["error", "completed"]


def test_manual_compaction_uses_compact_model_window_not_main_model(tmp_path: Path) -> None:
    main_config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI,
        model_id="main-200k",
        context_limit=200_000,
    )
    compact_config = llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI,
        model_id="compact-8k",
        context_limit=8_192,
    )
    main_client = _CapturingSummarizerClient(main_config)
    compact_client = _CapturingSummarizerClient(compact_config)
    main_profile = AgentProfile(llm_client=main_client, system_prompt="sys", tools=[], attachments=[])
    # ~4.2k estimated tokens: below 200k main model keep_recent_tokens (~30k), above 8k compact model (~1.2k).
    session = Session(
        work_dir=tmp_path,
        conversation_history=[
            _text_user("earlier context " * 600),
            _text_assistant("earlier answer " * 600),
            _text_user("recent question " * 400),
            _text_assistant("recent answer " * 400),
        ],
    )

    result = arun(
        run_compaction(
            session=session,
            reason=CompactionReason.MANUAL,
            focus=None,
            llm_client=compact_client,
            main_profile=main_profile,
        )
    )
    assert result.summary
    assert result.first_kept_index > 0

    with pytest.raises(ValueError, match="Nothing to compact"):
        arun(
            run_compaction(
                session=session,
                reason=CompactionReason.THRESHOLD,
                focus=None,
                llm_client=compact_client,
                main_profile=main_profile,
            )
        )
