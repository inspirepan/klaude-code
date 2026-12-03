import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

import klaude_code.agent.task as task_module
from klaude_code.agent.agent import Agent
from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.cache_break_detection import CacheTracker
from klaude_code.agent.compaction import CompactionResult, should_compact_threshold
from klaude_code.agent.context_usage import estimate_llm_input_tokens
from klaude_code.protocol import events, llm_param, message, tools
from klaude_code.session import Session
from klaude_code.tool.core.offload import HeadTailOffloadStrategy
from tests.agent.agent_harness import FakeLLMClient


def _user(text: str) -> message.UserMessage:
    return message.UserMessage(parts=[message.TextPart(text=text)])


def _answer(text: str) -> message.AssistantMessage:
    return message.AssistantMessage(parts=[message.TextPart(text=text)], stop_reason="stop")


def _tool_batch(name: str, call_id: str, arguments: str, output: str) -> list[message.HistoryEvent]:
    return [
        message.AssistantMessage(
            parts=[message.ToolCallPart(tool_name=name, call_id=call_id, arguments_json=arguments)]
        ),
        message.ToolResultMessage(tool_name=name, call_id=call_id, output_text=output, status="success"),
    ]


def test_main_request_cache_tracker_and_compaction_fork_share_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        session = Session.create(work_dir=tmp_path)
        client = FakeLLMClient()
        agent = Agent(session, AgentProfile(llm_client=client, system_prompt="test", attachments=[], tools=[]))
        original_write = json.dumps({"file_path": "draft.txt", "content": "x" * 42_000})
        history = [
            _user("original task"),
            message.AssistantMessage(parts=[], stop_reason="length"),
            *_tool_batch(tools.WRITE, "original", original_write, "written"),
            *_tool_batch(tools.WRITE, "replacement", '{"file_path":"draft.txt","content":"final"}', "written"),
            _user("middle"),
            _answer("a" * 24_000),
            _user("recent"),
            _answer("b" * 24_000),
        ]
        session.append_history(history)
        raw = [item.model_dump() for item in history]

        tracked: list[list[message.Message] | None] = []
        real_record = CacheTracker.record_pre_call_state

        def record(
            tracker: CacheTracker,
            system: str | None,
            schemas: list[llm_param.ToolSchema],
            model: str,
            messages: list[message.Message] | None = None,
        ) -> None:
            tracked.append(messages)
            real_record(tracker, system, schemas, model, messages)

        monkeypatch.setattr(CacheTracker, "record_pre_call_state", record)
        requests: list[llm_param.LLMCallParameter] = []

        def respond(param: llm_param.LLMCallParameter) -> list[message.LLMStreamItem]:
            requests.append(param)
            return [_answer("done")]

        client.enqueue_factory(respond)
        session.append_history([_user("first turn")])
        _ = [event async for event in agent.run_task(message.UserInputPayload(text="first turn"))]

        first = requests[0].input
        assert tracked == [first]
        assert not any(isinstance(item, message.AssistantMessage) and item.stop_reason == "length" for item in first)
        writes = {
            part.call_id: json.loads(part.arguments_json)["content"]
            for item in first
            if isinstance(item, message.AssistantMessage)
            for part in item.parts
            if isinstance(part, message.ToolCallPart) and part.tool_name == tools.WRITE
        }
        assert writes == {
            "original": "[Content omitted because a later successful Write replaced this file.]",
            "replacement": "final",
        }
        assert [item.model_dump() for item in session.conversation_history[: len(raw)]] == raw

        real_compact = task_module.run_compaction

        async def compact(**kwargs: Any) -> CompactionResult:
            assert kwargs["hygiene_state"] is agent.hygiene_state
            return await real_compact(**kwargs)

        monkeypatch.setattr(task_module, "run_compaction", compact)
        client.get_llm_config().context_limit = 18_000
        client.get_llm_config().max_tokens = 4_000
        client.enqueue_factory(respond)
        client.enqueue_factory(respond)
        session.append_history([_user("second turn")])
        collected = [event async for event in agent.run_task(message.UserInputPayload(text="second turn"))]

        parent, fork, resumed = requests
        prefix = fork.input[:-1]
        assert any(isinstance(item, message.ToolResultMessage) and item.call_id == "original" for item in prefix)
        assert prefix == parent.input[: len(prefix)]
        assert (fork.system, fork.tools, fork.prompt_cache_key) == (
            parent.system,
            parent.tools,
            parent.prompt_cache_key,
        )
        assert tracked == [parent.input, resumed.input]
        assert [event.fallback_used for event in collected if isinstance(event, events.ForkCacheHitRateEvent)] == [
            False
        ]
        assert agent.hygiene_state.folded_up_to_index == 0
        assert [item.model_dump() for item in session.conversation_history[: len(raw)]] == raw

    asyncio.run(_run())


def test_micro_pruning_rechecks_budget_before_using_compaction_model(tmp_path: Path) -> None:
    async def _run() -> None:
        session = Session.create(work_dir=tmp_path)
        client = FakeLLMClient()
        config = client.get_llm_config()
        config.context_limit = 16_000
        config.max_tokens = 2_000
        agent = Agent(session, AgentProfile(llm_client=client, system_prompt=None, attachments=[], tools=[]))
        strategy = HeadTailOffloadStrategy(
            max_length=44_000, head_chars=21_000, tail_chars=21_000, offload_dir=str(tmp_path)
        )
        offloaded = strategy.process("x" * 60_000)
        session.append_history(
            [
                _user("search"),
                *_tool_batch(tools.BASH, "old", "{}", offloaded.output),
                *_tool_batch(tools.BASH, "recent-1", "{}", "a"),
                *_tool_batch(tools.BASH, "recent-2", "{}", "b"),
                _user("next"),
            ]
        )
        preflight = estimate_llm_input_tokens(session.get_llm_history(), system_prompt=None, tools=[])
        assert should_compact_threshold(
            session=session, config=None, llm_config=config, estimated_input_tokens=preflight
        )

        def respond(param: llm_param.LLMCallParameter) -> list[message.LLMStreamItem]:
            outputs = {
                item.call_id: item.output_text for item in param.input if isinstance(item, message.ToolResultMessage)
            }
            assert outputs == {
                "old": f"[Full tool output saved to: {offloaded.offloaded_path}]",
                "recent-1": "a",
                "recent-2": "b",
            }
            assert param.max_tokens is None
            return [_answer("done")]

        client.enqueue_factory(respond)
        collected = [event async for event in agent.run_task(message.UserInputPayload(text="next"))]

        assert not any(isinstance(event, events.CompactionStartEvent) for event in collected)
        assert any(isinstance(event, events.TaskFinishEvent) for event in collected)
        assert any(
            isinstance(item, message.ToolResultMessage) and item.output_text == offloaded.output
            for item in session.conversation_history
        )

    asyncio.run(_run())


def test_preflight_counts_system_tools_and_attachments_then_clamps_after_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _run() -> None:
        session = Session.create(work_dir=tmp_path)
        client = FakeLLMClient()
        config = client.get_llm_config()
        config.context_limit = 16_000
        config.max_tokens = 2_500
        session.append_history([_user("m" * 11_400), _user("next")])
        system = "s" * 11_400
        schemas = [
            llm_param.ToolSchema(
                name="Example", type="function", description="test", parameters={"description": "t" * 11_400}
            )
        ]
        attachment_count = 0

        async def attachment(_: Session) -> message.DeveloperMessage:
            nonlocal attachment_count
            attachment_count += 1
            return message.DeveloperMessage(parts=[message.TextPart(text="a" * 11_400)])

        agent = Agent(
            session, AgentProfile(llm_client=client, system_prompt=system, attachments=[attachment], tools=schemas)
        )
        checked_inputs: list[int] = []

        def threshold(*, estimated_input_tokens: int, **kwargs: Any) -> bool:
            checked_inputs.append(estimated_input_tokens)
            return should_compact_threshold(estimated_input_tokens=estimated_input_tokens, **kwargs)

        async def compact(**_: Any) -> CompactionResult:
            raw = session.get_llm_history()
            assert attachment_count == 1
            assert checked_inputs == [estimate_llm_input_tokens(raw, system_prompt=system, tools=schemas)]
            for tokens_without_one_component in (
                estimate_llm_input_tokens(raw, system_prompt=None, tools=schemas),
                estimate_llm_input_tokens(raw, system_prompt=system, tools=[]),
                estimate_llm_input_tokens(
                    [item for item in raw if not isinstance(item, message.DeveloperMessage)],
                    system_prompt=system,
                    tools=schemas,
                ),
            ):
                assert not should_compact_threshold(
                    session=session, config=None, llm_config=config, estimated_input_tokens=tokens_without_one_component
                )
            return CompactionResult(
                summary="c" * 21_500,
                first_kept_index=1,
                tokens_before=checked_inputs[0],
                details=None,
                kept_items_brief=[],
            )

        monkeypatch.setattr(task_module, "should_compact_threshold", threshold)
        monkeypatch.setattr(task_module, "run_compaction", compact)

        def respond(param: llm_param.LLMCallParameter) -> list[message.LLMStreamItem]:
            assert attachment_count == 2
            assert sum(isinstance(item, message.DeveloperMessage) for item in param.input) == 1
            estimated = estimate_llm_input_tokens(param.input, system_prompt=param.system, tools=param.tools or [])
            assert checked_inputs == [checked_inputs[0], estimated]
            assert param.max_tokens == 16_000 - estimated
            assert 1_024 <= param.max_tokens < 2_500
            return [_answer("done")]

        client.enqueue_factory(respond)
        collected = [event async for event in agent.run_task(message.UserInputPayload(text="next"))]
        assert sum(isinstance(event, events.CompactionStartEvent) for event in collected) == 1
        assert any(isinstance(event, events.TaskFinishEvent) for event in collected)

    asyncio.run(_run())


def test_exhausted_output_headroom_attempts_compaction_without_sending_zero_max_tokens(tmp_path: Path) -> None:
    async def _run() -> None:
        session = Session.create(work_dir=tmp_path)
        session.append_history([_user("hello")])
        client = FakeLLMClient()
        config = client.get_llm_config()
        config.context_limit = 4_000
        config.max_tokens = 4_000
        profile = AgentProfile(llm_client=client, system_prompt="s" * 16_000, attachments=[], tools=[])
        agent = Agent(session, profile)
        client.enqueue(_answer("should never be requested"))

        collected = [event async for event in agent.run_task(message.UserInputPayload(text="hello"))]

        assert [event.reason for event in collected if isinstance(event, events.CompactionStartEvent)] == ["threshold"]
        assert any(isinstance(event, events.ErrorEvent) and not event.can_retry for event in collected)
        assert client.pending_count == 1

    asyncio.run(_run())


def test_text_only_preflight_estimates_projected_image_placeholders(tmp_path: Path) -> None:
    async def run() -> None:
        session = Session.create(work_dir=tmp_path)
        client = FakeLLMClient()
        config = client.get_llm_config()
        config.supports_vision = False
        config.context_limit = 8_192
        config.max_tokens = 1_024
        session.append_history(
            [message.UserMessage(parts=[message.ImageURLPart(url=f"https://example.com/{i}.png") for i in range(16)])]
        )
        client.enqueue(_answer("request reached the model"))
        agent = Agent(session, AgentProfile(llm_client=client, system_prompt="", attachments=[], tools=[]))
        collected = [event async for event in agent.run_task(message.UserInputPayload(text="hello"))]
        assert [event.task_result for event in collected if isinstance(event, events.TaskFinishEvent)] == [
            "request reached the model"
        ]

    asyncio.run(run())


@pytest.mark.parametrize("context_limit", [None, 100_000])
def test_preflight_rejects_unclamped_fixed_thinking_budget(tmp_path: Path, context_limit: int | None) -> None:
    async def run() -> None:
        session = Session.create(work_dir=tmp_path)
        client = FakeLLMClient()
        config = client.get_llm_config()
        config.protocol = llm_param.LLMClientProtocol.ANTHROPIC
        config.thinking = llm_param.Thinking(type="enabled", budget_tokens=2_048)
        config.context_limit = context_limit
        config.max_tokens = 2_048
        client.enqueue(_answer("must not be requested"))
        agent = Agent(session, AgentProfile(llm_client=client, system_prompt="", attachments=[], tools=[]))
        collected = [event async for event in agent.run_task(message.UserInputPayload(text="hello"))]
        assert client.pending_count == 1
        assert any(isinstance(event, events.ErrorEvent) and not event.can_retry for event in collected)

    asyncio.run(run())
