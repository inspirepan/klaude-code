from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Literal, override

import pytest

from klaude_code.agent.agent import Agent
from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.cache_warmer import (
    CacheWarmer,
    evaluate,
    get_cache_warming_delay_s,
    get_prompt_cache_ttl_s,
    is_replayable,
)
from klaude_code.agent.session_stats import build_session_stats_ui_extra
from klaude_code.cli.cost_cmd import _aggregate_session_entries
from klaude_code.control.runtime.registry import SessionRegistry
from klaude_code.llm.anthropic.client import build_payload as build_anthropic_payload
from klaude_code.llm.client import LLMClientABC, LLMStreamABC
from klaude_code.llm.openai_responses.client import build_payload as build_responses_payload
from klaude_code.llm.usage import calculate_cost
from klaude_code.protocol import events, llm_param, message, op
from klaude_code.protocol.models import TaskMetadataItem, Usage
from klaude_code.protocol.models.cache_warming import CacheWarmingMode
from klaude_code.session.history import scan_history
from klaude_code.session.search import scan_search
from klaude_code.session.session import Session
from klaude_code.tool.core.abc import ToolABC
from klaude_code.tool.core.context import ToolContext
from tests.agent.agent_harness import ScriptedLLMStream

Protocol = llm_param.LLMClientProtocol


def _config(protocol: Protocol = Protocol.ANTHROPIC, **update: object) -> llm_param.LLMConfigParameter:
    return llm_param.LLMConfigParameter(
        provider_name="test-provider",
        protocol=protocol,
        model_id="claude-sonnet-5-5",
        max_tokens=1024,
        context_limit=200_000,
        cost=llm_param.Cost(input=5, output=25, cache_read=0.5, cache_write=6.25, cache_write_1h=10),
    ).model_copy(update=update)


def _assistant(*parts: message.Part, warm: bool = False) -> message.AssistantMessage:
    return message.AssistantMessage(
        parts=list(parts),
        stop_reason="length"
        if warm
        else "tool_use"
        if any(isinstance(p, message.ToolCallPart) for p in parts)
        else "stop",
        usage=Usage(
            input_tokens=120_000,
            output_tokens=1 if warm else 20,
            cached_tokens=120_000 if warm else 60_000,
            cache_read_cost=0.06 if warm else 0.03,
            input_cost=0 if warm else 0.30,
            output_cost=0.000025 if warm else 0.0005,
            model_name="claude-sonnet-5-5",
            provider="test-provider",
        ),
    )


class Clock:
    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.pending: list[asyncio.Future[None]] = []

    def time(self) -> float:
        return self.now

    async def sleep(self, _seconds: float) -> None:
        timer = asyncio.get_running_loop().create_future()
        self.pending.append(timer)
        await timer

    async def tick(self, seconds: float = 270) -> None:
        await asyncio.sleep(0)
        timer = next(timer for timer in self.pending if not timer.done())
        self.now += seconds
        timer.set_result(None)
        await asyncio.sleep(0)


class Client(LLMClientABC):
    def __init__(self, config: llm_param.LLMConfigParameter | None = None) -> None:
        super().__init__(config or _config())
        self.calls: list[llm_param.LLMCallParameter] = []
        self.real_responses: list[message.AssistantMessage] = []
        self.warm_failure: Literal["exception", "error", "aborted"] | None = None
        self.warm_items: list[message.LLMStreamItem] | None = None
        self.before_send_delay: tuple[Clock, float] | None = None
        self.block_warm = False
        self.warm_started = asyncio.Event()
        self.warm_cancelled = asyncio.Event()

    @classmethod
    @override
    def create(cls, config: llm_param.LLMConfigParameter) -> Client:
        return cls(config)

    @override
    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        if param.before_dispatch is not None:
            if self.before_send_delay is not None:
                clock, duration = self.before_send_delay
                clock.now += duration
            param.before_dispatch()
        self.calls.append(param)
        if param.before_dispatch is None:
            return ScriptedLLMStream([self.real_responses.pop(0)])
        self.warm_started.set()
        if self.block_warm:
            try:
                await asyncio.Future[None]()
            finally:
                self.warm_cancelled.set()
        if self.warm_failure == "exception":
            raise ConnectionError("provider unavailable")
        if self.warm_failure == "error":
            return ScriptedLLMStream([message.StreamErrorItem(error="provider unavailable", retryable=True)])
        if self.warm_failure == "aborted":
            return ScriptedLLMStream([message.AssistantMessage(parts=[], stop_reason="aborted")])
        if self.warm_items is not None:
            return ScriptedLLMStream(self.warm_items)
        return ScriptedLLMStream([_assistant(message.TextPart(text="discard"), warm=True)])


def _start(warmer: CacheWarmer, client: Client, session: Session, *, prompt_usage: bool = True) -> None:
    warmer.start(client, llm_param.LLMCallParameter(input=[]), is_current=lambda: True)
    if prompt_usage:
        session.append_history([_assistant(message.TextPart(text="real"))])


@pytest.mark.parametrize(("ttl", "delay"), [(0, None), (10, None), (10.5, 1), (50, 40), (300, 270), (3600, 3240)])
def test_refresh_delay(ttl: float, delay: float | None) -> None:
    assert get_cache_warming_delay_s(ttl) == delay


@pytest.mark.parametrize(
    ("protocol", "model", "retention", "base_url", "ttl"),
    [
        (Protocol.ANTHROPIC, "claude-sonnet-5-5", None, None, 300),
        (Protocol.ANTHROPIC, "claude-sonnet-5-5", "long", None, 3600),
        (Protocol.BEDROCK, "global.anthropic.claude-sonnet-5-5", "long", None, 3600),
        (Protocol.BEDROCK, "global.anthropic.claude-sonnet-5-5", "none", None, None),
        (Protocol.RESPONSES, "gpt-5", "short", None, 300),
        (Protocol.RESPONSES, "gpt-5.5", "long", None, 86400),
        (Protocol.RESPONSES, "gpt-5.5", "short", None, 1800),
        (Protocol.RESPONSES, "gpt-4o", "long", None, None),
        (Protocol.RESPONSES, "gpt-5.5", None, None, 86400),
        (Protocol.RESPONSES, "gpt-5.6-sol", "short", None, 1800),
        (Protocol.RESPONSES, "gpt-6.2-sol", "short", None, 1800),
        (Protocol.RESPONSES, "gpt-6.2-sol", None, None, 1800),
        (Protocol.RESPONSES, "gpt-6.2-sol", "long", None, 1800),
        (Protocol.RESPONSES, "gpt-6.2-sol", "none", None, None),
        (Protocol.RESPONSES, "gpt-5.5", "short", "https://example.volces.com", None),
        (Protocol.RESPONSES, "gpt-5.5", "short", "https://example.com/v1", None),
        (Protocol.RESPONSES, "unrecognized-model", "short", None, None),
        (Protocol.OPENROUTER, "gpt-5", "short", None, None),
        (Protocol.CHATGPT_OAUTH, "gpt-5", "short", None, None),
    ],
)
def test_prompt_cache_ttl(
    protocol: Protocol, model: str, retention: str | None, base_url: str | None, ttl: float | None
) -> None:
    config = _config(protocol, model_id=model, cache_retention=retention, base_url=base_url)
    assert get_prompt_cache_ttl_s(config, llm_param.LLMCallParameter(input=[])) == ttl


@pytest.mark.parametrize("protocol", [Protocol.ANTHROPIC, Protocol.BEDROCK])
def test_replay_with_anthropic_thinking(protocol: Protocol) -> None:
    param = llm_param.LLMCallParameter(input=[])
    assert is_replayable(_config(protocol), param)
    assert not is_replayable(_config(protocol, thinking=llm_param.Thinking(type="enabled")), param)
    assert not is_replayable(_config(protocol, thinking=llm_param.Thinking(budget_tokens=2048)), param)
    assert is_replayable(_config(protocol, thinking=llm_param.Thinking(type="disabled")), param)
    assert is_replayable(_config(protocol, thinking=llm_param.Thinking(type="adaptive")), param)
    assert is_replayable(_config(Protocol.RESPONSES, thinking=llm_param.Thinking(type="enabled")), param)


def test_adapters_keep_replay_settings() -> None:
    original = llm_param.LLMCallParameter(
        model_id="claude-sonnet-5-5",
        input=[message.UserMessage(parts=message.text_parts_from_str("hello"))],
        max_tokens=2048,
        system="system",
        thinking=llm_param.Thinking(type="adaptive"),
        effort="high",
        cache_retention="long",
        prompt_cache_key="cache-key",
    )
    replay = original.model_copy(update={"max_tokens": 1, "before_dispatch": lambda: None})
    real = build_anthropic_payload(original)
    warm = build_anthropic_payload(replay)
    assert warm == {**real, "max_tokens": 1}
    assert warm["thinking"]["type"] == "adaptive"
    original.model_id = replay.model_id = "gpt-6.2-sol"
    replay.max_tokens = 16
    assert build_responses_payload(replay) == {**build_responses_payload(original), "max_output_tokens": 16}


def test_economics_for_streaming_idle_and_retention() -> None:
    config = _config(Protocol.BEDROCK)
    usage = Usage(input_tokens=6_000, cached_tokens=19_000, cache_write_tokens=1_000)
    param = llm_param.LLMCallParameter(input=[])
    streaming = evaluate(config, param, usage, phase="streaming")
    assert streaming.warm_cost == pytest.approx(0.010025)
    assert streaming.miss_cost == pytest.approx(0.115)
    assert streaming.expected_savings == pytest.approx(0.104975)
    assert streaming.continuation_probability == 1
    assert streaming.economics_available
    assert streaming.action == "warm"
    idle = evaluate(config, param, usage, phase="idle")
    assert idle.expected_savings == pytest.approx(0.007225)
    assert idle.continuation_probability == 0.15
    assert idle.action == "stop"
    param.cache_retention = "long"
    long = evaluate(config, param, usage, phase="streaming")
    assert long.expected_savings == pytest.approx(0.179975)


@pytest.mark.parametrize("one_hour_rate", [None, 12.0])
def test_one_hour_economics_use_billing_write_rate(one_hour_rate: float | None) -> None:
    cost = llm_param.Cost(input=5, output=25, cache_read=0.5, cache_write_1h=one_hour_rate)
    usage = Usage(input_tokens=20_000, cache_write_tokens=20_000, cache_write_1h_tokens=20_000)
    calculate_cost(usage, cost)
    param = llm_param.LLMCallParameter(input=[], cache_retention="long")
    decision = evaluate(_config(cost=cost), param, usage, phase="streaming")
    assert decision.economics_available
    assert usage.cache_write_cost is not None
    assert decision.miss_cost == pytest.approx(usage.cache_write_cost - 0.01)


@pytest.mark.parametrize(
    "cost",
    [
        llm_param.Cost(cache_write=8, output=25),
        llm_param.Cost(cache_read=0.5, output=25),
        llm_param.Cost(cache_read=0.5, cache_write=8),
        llm_param.Cost(input=5, output=25, cache_read=0.5, cache_write_1h=0),
    ],
)
def test_economics_require_positive_resolved_rates(cost: llm_param.Cost) -> None:
    param = llm_param.LLMCallParameter(input=[], cache_retention="long" if cost.cache_write_1h == 0 else "short")
    result = evaluate(_config(cost=cost), param, Usage(input_tokens=120_000), phase="streaming")
    assert not result.economics_available
    assert result.action == "stop"


def test_economics_threshold_and_missing_inputs() -> None:
    param = llm_param.LLMCallParameter(input=[])
    config = _config(cost=llm_param.Cost(input=7, output=25, cache_read=1))
    assert evaluate(config, param, Usage(input_tokens=10_004), phase="streaming").action == "stop"
    assert evaluate(config, param, Usage(input_tokens=10_005), phase="streaming").action == "warm"
    no_cache_discount = _config(cost=llm_param.Cost(input=100, output=25))
    assert evaluate(no_cache_discount, param, Usage(input_tokens=100_000), phase="streaming").action == "stop"
    for model, usage in [
        (_config(cost=None), Usage(input_tokens=100_000)),
        (_config(cost=llm_param.Cost()), Usage(input_tokens=100_000)),
        (_config(cost=llm_param.Cost(input=100, currency="CNY")), Usage(input_tokens=100_000)),
        (config, None),
        (config, Usage()),
    ]:
        decision = evaluate(model, param, usage, phase="streaming")
        assert not decision.economics_available
        assert decision.action == "stop"


@pytest.mark.parametrize("provider_preparation", [False, True])
def test_wall_clock_deadline_stops_before_sending(tmp_path: Path, provider_preparation: bool) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        client = Client()
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        _start(warmer, client, session)
        if provider_preparation:
            client.before_send_delay = (clock, 16)
        await clock.tick(270 if provider_preparation else 286)
        assert not client.calls
        assert not session.cache_warm_requests
        assert warmer.status.reason == "cache refresh deadline missed"
        await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("mode", "cycle_count", "reason"),
    [("streaming", 13, "one-hour safety limit reached"), ("always", 6, "30-minute idle safety limit reached")],
)
def test_successful_warms_leave_original_safety_age(
    tmp_path: Path, mode: CacheWarmingMode, cycle_count: int, reason: str
) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        warmer = CacheWarmer(session, lambda: mode, now_fn=clock.time, sleep_fn=clock.sleep)
        client = Client(_config(cost=llm_param.Cost(input=5, output=25, cache_read=0.5, cache_write=8)))
        _start(warmer, client, session)
        if mode == "always":
            warmer.on_agent_settled()
            assert warmer.status.phase == "idle"
        for _ in range(cycle_count):
            assert warmer.status.state == "scheduled"
            await clock.tick()
        assert len(client.calls) == len(session.cache_warm_requests) == cycle_count
        assert warmer.status.reason == reason
        await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("mode", ["off", "streaming"])
def test_off_and_streaming_settlement_do_not_warm(tmp_path: Path, mode: CacheWarmingMode) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        warmer = CacheWarmer(session, lambda: mode, now_fn=clock.time, sleep_fn=clock.sleep)
        client = Client()
        _start(warmer, client, session)
        if mode == "streaming":
            await asyncio.sleep(0)
            assert warmer.status.state == "scheduled"
        warmer.on_agent_settled()
        await asyncio.sleep(0)
        assert warmer.status.state == "inactive"
        assert warmer.status.reason == ("cache warming disabled" if mode == "off" else "agent run settled")
        assert not client.calls
        await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("unknown", ["price", "prompt"])
def test_never_dispatch_without_economics(tmp_path: Path, unknown: str) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        # A previous real request's usage does not price the newly dispatched request.
        session.append_history([_assistant(message.TextPart(text="earlier request"))])
        clock = Clock()
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        client = Client(_config(cost=None)) if unknown == "price" else Client()
        _start(warmer, client, session, prompt_usage=unknown != "prompt")
        await clock.tick()
        assert not client.calls
        assert warmer.status.reason == "cache economics unavailable"
        await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("protocol", "repeat", "written", "expected_cap"),
    [
        (Protocol.ANTHROPIC, False, 0, None),
        (Protocol.BEDROCK, False, 0, None),
        (Protocol.ANTHROPIC, False, 120_000, 1),
        (Protocol.BEDROCK, False, 120_000, 1),
        (Protocol.RESPONSES, False, 0, 16),
        (Protocol.RESPONSES, True, 0, None),
    ],
)
def test_warm_requires_cache_evidence_from_origin(
    tmp_path: Path, protocol: Protocol, repeat: bool, written: int, expected_cap: int | None
) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        model_id = "gpt-4o" if protocol == Protocol.RESPONSES else "claude-sonnet-5-5"
        client = Client(_config(protocol, model_id=model_id, cache_retention="short"))
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        try:
            if repeat:
                previous = Usage(input_tokens=120_000, model_name=model_id, provider="test-provider")
                session.append_history([message.AssistantMessage(parts=[], usage=previous)])
            _start(warmer, client, session, prompt_usage=False)
            usage = Usage(
                input_tokens=120_000, cache_write_tokens=written, model_name=model_id, provider="test-provider"
            )
            session.append_history([message.AssistantMessage(parts=[], usage=usage)])
            await clock.tick()
            if expected_cap is None:
                assert not client.calls
                assert warmer.status.reason == "request did not establish a prompt cache"
            else:
                assert len(client.calls) == 1
                assert client.calls[0].max_tokens == expected_cap
        finally:
            await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("usage", "reason"),
    [
        (None, "cache warm usage unavailable"),
        (Usage(input_tokens=120_000), "cache warm did not hit cache"),
        (
            Usage(input_tokens=120_000, cache_write_tokens=120_000, cache_write_cost=0.75),
            "cache warm did not hit cache",
        ),
    ],
)
@pytest.mark.parametrize("prior_hit", [False, True])
def test_unsuccessful_refresh_stops_rescheduling(
    tmp_path: Path, usage: Usage | None, reason: str, prior_hit: bool
) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        client = Client()
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        try:
            _start(warmer, client, session)
            if prior_hit:
                await clock.tick()
                assert warmer.status.state == "scheduled"
            client.warm_items = [message.AssistantMessage(parts=[], usage=usage, stop_reason="length")]
            await clock.tick()
            assert warmer.status.state == "inactive"
            assert warmer.status.reason == reason
            assert len(client.calls) == (2 if prior_hit else 1)
            if usage is not None:
                assert session.cache_warm_requests[-1].usage == usage
        finally:
            await warmer.stop()

    asyncio.run(scenario())


def test_responses_replay_output_cap_matches_wire_economics_and_ledger(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        config = _config(Protocol.RESPONSES, model_id="gpt-4o", cache_retention="short")
        client = Client(config)
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        try:
            _start(warmer, client, session)
            await clock.tick()
            assert len(client.calls) == 1
            replay = client.calls[0]
            entry = session.cache_warm_requests[0]
            assert entry.options is not None
            assert (
                replay.max_tokens
                == build_responses_payload(replay)["max_output_tokens"]
                == entry.options["max_tokens"]
                == 16
            )
            usage = Usage(input_tokens=120_000, cached_tokens=120_000, output_tokens=16)
            calculate_cost(usage, config.cost)
            assert evaluate(config, replay, usage, phase="streaming").warm_cost == pytest.approx(usage.total_cost)
        finally:
            await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("emit_stream_error", [False, True])
def test_failed_refresh_records_terminal_usage(tmp_path: Path, emit_stream_error: bool) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        client = Client()
        usage = Usage(input_tokens=120_000, cache_write_tokens=120_000, cache_write_cost=0.75)
        client.warm_items = []
        if emit_stream_error:
            client.warm_items.append(message.StreamErrorItem(error="content filtered"))
        client.warm_items.append(message.AssistantMessage(parts=[], usage=usage, stop_reason="error"))
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        try:
            _start(warmer, client, session)
            await clock.tick()
            assert warmer.status.reason == "cache refresh failed"
            assert len(client.calls) == 1
            await session.wait_for_flush()
            (entry,) = Session.load(session.id, tmp_path).cache_warm_requests
            assert entry.kind == "cache_warm"
            assert entry.status == "error"
            assert entry.usage == usage
            if emit_stream_error:
                assert entry.error == "content filtered"
        finally:
            await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("failure", ["exception", "error", "aborted"])
def test_best_effort_failure_does_not_append_or_retry(
    tmp_path: Path, failure: Literal["exception", "error", "aborted"]
) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        clock = Clock()
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        client = Client()
        client.warm_failure = failure
        _start(warmer, client, session)
        await clock.tick()
        assert len(client.calls) == 1
        assert not session.cache_warm_requests
        assert len(session.conversation_history) == 1
        assert warmer.status.reason == "cache refresh failed"
        await warmer.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("stop_with", ["request", "model", "close", "settle"])
def test_inflight_warm_is_cancelled(tmp_path: Path, stop_with: str) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        client = Client()
        client.block_warm = True
        clock = Clock()
        profile = AgentProfile(llm_client=client, system_prompt="system", tools=[], attachments=[])
        agent = Agent(session, profile)
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        agent.cache_warmer = warmer

        async def unexpected_operation(operation: op.Operation) -> None:
            pytest.fail(f"unexpected {operation}")

        async def unexpected_rejection(operation: op.Operation, _reason: str | None) -> None:
            pytest.fail(f"unexpected rejection {operation}")

        registry = SessionRegistry(handle_operation=unexpected_operation, reject_operation=unexpected_rejection)
        registry.ensure_session_actor(session.id).set_agent(agent)
        try:
            _start(warmer, client, session)
            await clock.tick()
            assert client.warm_started.is_set()
            if stop_with == "request":
                _start(warmer, Client(), session)
            elif stop_with == "model":
                agent.set_model_profile(
                    AgentProfile(llm_client=Client(), system_prompt="system", tools=[], attachments=[])
                )
            elif stop_with == "close":
                assert await registry.close_session(session.id)
            else:
                warmer.on_agent_settled()
            await asyncio.wait_for(client.warm_cancelled.wait(), timeout=1)
            assert not session.cache_warm_requests
        finally:
            await registry.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("compact", [False, True])
def test_long_tool_keeps_exact_prefix_until_compaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, compact: bool
) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        user = message.UserMessage(parts=message.text_parts_from_str("run a slow tool"))
        session.append_history([user])
        clock = Clock()
        tool_started = asyncio.Event()
        tool_released = asyncio.Event()

        class SlowTool(ToolABC):
            @classmethod
            @override
            def schema(cls) -> llm_param.ToolSchema:
                return llm_param.ToolSchema(name="Slow", type="function", description="Slow tool", parameters={})

            @classmethod
            @override
            async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
                tool_started.set()
                await tool_released.wait()
                return message.ToolResultMessage(status="success", output_text="tool done")

        monkeypatch.setattr("klaude_code.agent.agent.get_registry", lambda: {"Slow": SlowTool})
        client = Client(_config(thinking=llm_param.Thinking(type="adaptive"), effort="high"))
        client.real_responses.extend(
            [
                _assistant(message.ToolCallPart(tool_name="Slow", call_id="slow", arguments_json="{}")),
                _assistant(message.TextPart(text="finished")),
            ]
        )
        agent = Agent(
            session, AgentProfile(llm_client=client, system_prompt="system", tools=[SlowTool.schema()], attachments=[])
        )
        warmer = CacheWarmer(session, lambda: "streaming", now_fn=clock.time, sleep_fn=clock.sleep)
        agent.cache_warmer = warmer

        async def run() -> list[events.Event]:
            return [event async for event in agent.run_task(message.UserInputPayload(text="run a slow tool"))]

        task = asyncio.create_task(run())
        try:
            await asyncio.wait_for(tool_started.wait(), timeout=2)
            assert len(client.calls) == 1
            assert len(session.conversation_history) == 2
            assert warmer.status.state == "scheduled"
            if compact:
                session.append_history([message.CompactionEntry(summary="replaced prefix", first_kept_index=2)])
            history_before = list(session.conversation_history)
            await clock.tick()
            assert session.conversation_history == history_before
            if compact:
                assert len(client.calls) == 1
                assert warmer.status.reason == "conversation context changed"
            else:
                assert len(client.calls) == 2
                real, warm = client.calls
                assert warm.input == real.input == [user]
                assert warm.max_tokens == 1
                assert build_anthropic_payload(warm) == {
                    **build_anthropic_payload(
                        real.model_copy(
                            update={"model_id": warm.model_id, "thinking": warm.thinking, "effort": warm.effort}
                        )
                    ),
                    "max_tokens": 1,
                }
                assert warm.prompt_cache_key == real.prompt_cache_key
                assert len(session.cache_warm_requests) == 1
            tool_released.set()
            emitted = await asyncio.wait_for(task, timeout=2)
            assert any(isinstance(event, events.TaskFinishEvent) for event in emitted)
            assert not any(isinstance(event, events.ErrorEvent) for event in emitted)
            assert len(client.calls) == (2 if compact else 3)
            await session.wait_for_flush()
            if not compact:
                loaded = Session.load(session.id, tmp_path)
                stats = build_session_stats_ui_extra(loaded)
                assert stats.task_count == 1
                assert stats.assistant_messages_count == stats.main_agent_by_model[0].step_count == 2
                main_usage = stats.main_agent_by_model[0].usage
                assert main_usage is not None
                assert main_usage.cached_tokens == 120_000
                assert main_usage.total_cost == pytest.approx(0.661)
                assert stats.usage.total_cost == pytest.approx(0.721025)
                entry = loaded.cache_warm_requests[0]
                assert entry.kind == "cache_warm"
                assert entry.options is not None and entry.options["max_tokens"] == 1
                assert all(not isinstance(item, message.LLMRequestEntry) for item in loaded.conversation_history)
                assert isinstance(loaded.conversation_history[-1], TaskMetadataItem)
                assert loaded.line_index_of(len(loaded.conversation_history) - 1) == len(loaded.conversation_history)
                rows = loaded._store.load_history_lines(loaded.id)
                hit = scan_search(rows, ["cache_warm"], limit=1).hits[0]
                assert scan_history(rows).statuses[hit.line_index].status == "sidecar"
                costs = _aggregate_session_entries(Session.paths(tmp_path).events_file(session.id))
                assert sum(row["cost_usd"] for row in costs) == pytest.approx(0.721025)
                assert warmer.status.reason == "agent run settled"
        finally:
            tool_released.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await agent.stop_cache_warming()

    asyncio.run(scenario())


def test_fork_preserves_compaction_anchor_across_warm_sidecar(tmp_path: Path) -> None:
    async def scenario() -> None:
        session = Session(work_dir=tmp_path)
        kept = message.UserMessage(parts=message.text_parts_from_str("kept"))
        session.append_history(
            [
                message.UserMessage(parts=message.text_parts_from_str("old")),
                message.LLMRequestEntry(kind="cache_warm"),
                kept,
            ]
        )
        session.append_history(
            [message.CompactionEntry(summary="summary", first_kept_index=1, first_kept_line=session.line_index_of(1))]
        )
        await session.wait_for_flush()
        fork = Session.load(session.id, tmp_path).fork()
        await fork.wait_for_flush()
        loaded = Session.load(fork.id, tmp_path)
        assert [
            message.join_text_parts(item.parts)
            for item in loaded.get_llm_history()
            if isinstance(item, message.UserMessage)
        ] == ["summary", "kept"]
        assert not loaded.cache_warm_requests

    asyncio.run(scenario())
