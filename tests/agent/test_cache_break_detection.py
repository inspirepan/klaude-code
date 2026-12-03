from __future__ import annotations

import asyncio
from base64 import b64encode
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.cache_break_detection import CacheTracker
from klaude_code.agent.cache_safe import is_cache_sharable
from klaude_code.agent.step import StepExecutionContext, StepExecutor
from klaude_code.llm.anthropic.client import AnthropicClient
from klaude_code.llm.client import LLMStreamABC
from klaude_code.protocol import events, llm_param, message
from klaude_code.protocol.models import Usage
from klaude_code.session.history import last_request_usage

from .agent_harness import FakeLLMClient, create_harness


@pytest.mark.parametrize(
    "change",
    [
        {"thinking": llm_param.Thinking(reasoning_effort="high")},
        {"effort": "high"},
        {"verbosity": "high"},
        {"fast_mode": True},
        {"cache_retention": "long"},
    ],
)
def test_cache_sharing_checks_request_settings(change: dict[str, object]) -> None:
    parent = FakeLLMClient()
    fork = FakeLLMClient()
    profile = AgentProfile(llm_client=parent, system_prompt=None, tools=[], attachments=[])
    assert is_cache_sharable(profile, fork)
    for key, value in change.items():
        setattr(fork.get_llm_config(), key, value)
    assert not is_cache_sharable(profile, fork)


def _make_tools(*names: str) -> list[llm_param.ToolSchema]:
    return [llm_param.ToolSchema(name=n, type="function", description=f"tool {n}", parameters={}) for n in names]


def _make_usage(cached: int = 0, input_tokens: int = 0, cache_write: int = 0) -> Usage:
    return Usage(cached_tokens=cached, input_tokens=input_tokens, cache_write_tokens=cache_write)


class TestCacheTrackerHitRate:
    def test_first_step_no_hit_rate(self) -> None:
        t = CacheTracker()
        t.update(_make_usage(cached=0, input_tokens=1000))
        assert t.last_hit_rate is None

    def test_second_step_hit_rate(self) -> None:
        t = CacheTracker()
        t.update(_make_usage(cached=0, input_tokens=10_000))
        t.update(_make_usage(cached=9_000, input_tokens=11_000))
        assert t.last_hit_rate is not None
        assert abs(t.last_hit_rate - 0.9) < 0.01

    def test_avg_hit_rate(self) -> None:
        t = CacheTracker()
        t.update(_make_usage(cached=0, input_tokens=10_000))
        t.update(_make_usage(cached=10_000, input_tokens=12_000))  # 1.0
        t.update(_make_usage(cached=6_000, input_tokens=14_000))  # 0.5
        assert t.avg_hit_rate is not None
        assert abs(t.avg_hit_rate - 0.75) < 0.01

    @pytest.mark.parametrize(("cached", "expected"), [(-10, 0.0), (1500, 1.0)])
    def test_hit_rate_stays_in_percent_bounds(self, cached: int, expected: float) -> None:
        t = CacheTracker()
        t.update(_make_usage(input_tokens=1000))
        t.update(_make_usage(cached=cached, input_tokens=2000))
        assert t.last_hit_rate == t.avg_hit_rate == expected

    def test_prev_step_input_tokens_uses_max(self) -> None:
        t = CacheTracker()
        # cached + cache_write > input_tokens
        t.update(_make_usage(cached=8_000, input_tokens=5_000, cache_write=4_000))
        assert t.prev_step_input_tokens == 12_000  # max(5000, 8000+4000)

    def test_restores_previous_step_from_session_history(self) -> None:
        t = CacheTracker()
        previous = message.AssistantMessage(
            parts=[],
            usage=_make_usage(input_tokens=10_000),
            stop_reason="stop",
        )

        t.restore_previous_usage(last_request_usage([previous, message.UserMessage(parts=[])]))
        t.record_pre_call_state("prompt", _make_tools("bash"), "model")
        t.update(_make_usage(cached=9_000, input_tokens=11_000))

        assert t.last_prev_input_tokens == 10_000
        assert t.last_hit_rate == 0.9

    def test_does_not_restore_across_compaction(self) -> None:
        t = CacheTracker()
        previous = message.AssistantMessage(
            parts=[],
            usage=_make_usage(input_tokens=10_000),
            stop_reason="stop",
        )
        compaction = message.CompactionEntry(summary="summary", first_kept_index=0)

        t.restore_previous_usage(last_request_usage([previous, compaction]))
        t.update(_make_usage(cached=9_000, input_tokens=11_000))

        assert t.last_hit_rate is None

    def test_restores_request_after_compaction(self) -> None:
        before = message.AssistantMessage(
            parts=[],
            usage=_make_usage(input_tokens=10_000),
            stop_reason="stop",
        )
        compaction = message.CompactionEntry(summary="summary", first_kept_index=0)
        after = message.AssistantMessage(
            parts=[],
            usage=_make_usage(input_tokens=6_000),
            stop_reason="stop",
        )

        assert last_request_usage([before, compaction, after]) is after.usage

    def test_invalid_latest_usage_does_not_restore_older_request(self) -> None:
        previous = message.AssistantMessage(
            parts=[],
            usage=_make_usage(input_tokens=10_000),
            stop_reason="stop",
        )
        latest = message.AssistantMessage(parts=[], usage=Usage(), stop_reason="stop")

        assert last_request_usage([previous, latest]) is None


class TestCacheTrackerBreakDetection:
    @pytest.mark.parametrize("output_tokens", [0, 100])
    def test_missing_prompt_usage_preserves_baseline(self, output_tokens: int) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "model")
        t.update(_make_usage(cached=40_000, input_tokens=50_000))
        t.record_pre_call_state("prompt", _make_tools("bash"), "model")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        assert t.avg_hit_rate == 1.0

        t.record_pre_call_state("unreported prompt", _make_tools("read"), "other-model")
        assert t.update(Usage(output_tokens=output_tokens)) is None
        assert t.prev_step_input_tokens == 60_000
        assert t.last_hit_rate is None
        assert t.last_cached_tokens == 0
        assert t.last_prev_input_tokens == 0
        assert t.avg_hit_rate == 1.0

        t.record_pre_call_state("prompt", _make_tools("bash"), "model")
        report = t.update(_make_usage(cached=0, input_tokens=70_000))
        assert report is not None
        assert report.prev_cached_tokens == 50_000
        assert report.prev_snapshot.model_name == "model"
        assert "prompt unchanged" in report.reason
        assert t.last_prev_input_tokens == 60_000
        assert t.last_hit_rate == 0.0
        assert t.avg_hit_rate == 0.5

    def test_first_call_no_report(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        assert t.update(_make_usage(cached=50_000, input_tokens=60_000)) is None

    def test_stable_cache_no_report(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        assert t.update(_make_usage(cached=50_000, input_tokens=70_000)) is None

    def test_small_drop_no_report(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        # 1000 drop, below threshold
        assert t.update(_make_usage(cached=49_000, input_tokens=60_000)) is None

    def test_significant_drop_reports(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        report = t.update(_make_usage(cached=10_000, input_tokens=60_000))
        assert report is not None
        assert report.token_drop == 40_000

    def test_restored_history_baseline_detects_drop(self) -> None:
        t = CacheTracker()
        previous = message.AssistantMessage(
            parts=[],
            usage=_make_usage(cached=50_000, input_tokens=60_000),
            stop_reason="stop",
        )
        t.restore_previous_usage(last_request_usage([previous]))
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")

        report = t.update(_make_usage(cached=10_000, input_tokens=60_000))

        assert report is not None
        assert report.token_drop == 40_000

    def test_report_message_is_multiline_and_readable(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        report = t.update(_make_usage(cached=10_000, input_tokens=60_000))

        assert report is not None
        summary_lines = report.summary.splitlines()
        assert report.compact_summary == "Prompt cache break detected: likely server-side (prompt unchanged, <5min gap)"
        assert summary_lines[0].startswith("Prompt cache break detected: ")
        assert summary_lines[1] == "Cached tokens: 50,000 -> 10,000 (drop: 40,000)"
        assert report.format_message("/tmp/cache-break.txt").splitlines() == [
            *summary_lines,
            "Report: /tmp/cache-break.txt",
        ]

    def test_system_prompt_change_detected(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt v1", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt v2 longer", _make_tools("bash"), "claude-sonnet-4-20250514")
        report = t.update(_make_usage(cached=10_000, input_tokens=60_000))
        assert report is not None
        assert "system prompt changed" in report.reason

    @pytest.mark.parametrize("mutate_prefix", [False, True])
    def test_reports_message_prefix_mutations_but_ignores_appended_turns(self, mutate_prefix: bool) -> None:
        t = CacheTracker()
        prefix = message.UserMessage(parts=[message.TextPart(text="first user message")])
        follow_up = message.UserMessage(parts=[message.TextPart(text="follow up")])
        t.record_pre_call_state("system", [], "model", [prefix])
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        if mutate_prefix:
            prefix.parts.append(message.TextPart(text="edited"))
        t.record_pre_call_state("system", [], "model", [prefix, follow_up])

        report = t.update(_make_usage(cached=10_000, input_tokens=61_000))
        assert report is not None
        if mutate_prefix:
            assert report.reason.startswith("message prefix changed (first difference at message 1")
            assert report.reason in Path(report.write_report()).read_text()
        else:
            assert "likely server-side" in report.reason

    def test_model_change_detected(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-opus-4-20250514")
        report = t.update(_make_usage(cached=0, input_tokens=60_000))
        assert report is not None
        assert "model changed" in report.reason

    def test_tool_change_detected(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash", "read"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt", _make_tools("bash", "read", "write"), "claude-sonnet-4-20250514")
        report = t.update(_make_usage(cached=10_000, input_tokens=60_000))
        assert report is not None
        assert "tools changed" in report.reason

    def test_compaction_resets_baseline(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.notify_compaction()
        t.record_pre_call_state("prompt", _make_tools("bash"), "claude-sonnet-4-20250514")
        assert t.update(_make_usage(cached=10_000, input_tokens=30_000)) is None
        assert t.last_hit_rate is None

    def test_report_write(self) -> None:
        t = CacheTracker()
        t.record_pre_call_state("prompt v1", _make_tools("bash"), "claude-sonnet-4-20250514")
        t.update(_make_usage(cached=50_000, input_tokens=60_000))
        t.record_pre_call_state("prompt v2", _make_tools("bash"), "claude-sonnet-4-20250514")
        report = t.update(_make_usage(cached=10_000, input_tokens=60_000))
        assert report is not None
        path_str = report.write_report()
        path = Path(path_str)
        assert path.exists()
        content = path.read_text()
        assert "Prompt Cache Break Report" in content


@pytest.mark.parametrize(
    ("protocol", "last_image_valid"),
    [
        (llm_param.LLMClientProtocol.ANTHROPIC, True),
        (llm_param.LLMClientProtocol.ANTHROPIC, False),
        (llm_param.LLMClientProtocol.OPENAI, True),
    ],
)
def test_cache_tracker_detects_anthropic_image_resize_band_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, protocol: llm_param.LLMClientProtocol, last_image_valid: bool
) -> None:
    async def _test() -> None:
        harness = await create_harness(work_dir=tmp_path, monkeypatch=monkeypatch)
        client = harness.fake_llm
        client.get_llm_config().protocol = protocol
        anthropic = AnthropicClient(
            llm_param.LLMConfigParameter(protocol=protocol, model_id="claude-sonnet-4-6", api_key="test")
        )
        monkeypatch.setattr(anthropic.client.beta.messages, "create", lambda **_kwargs: None)
        scripted_call = client.call

        async def call_with_prepared_images(param: llm_param.LLMCallParameter) -> LLMStreamABC:
            scripted_stream = await scripted_call(param)
            if protocol is llm_param.LLMClientProtocol.ANTHROPIC:
                provider_stream = await anthropic.call(param)
                scripted_stream.request_image_hashes = provider_stream.request_image_hashes
            return scripted_stream

        monkeypatch.setattr(client, "call", call_with_prepared_images)
        tracker = CacheTracker()
        context = StepExecutionContext(
            session_ctx=harness.session_ctx,
            llm_client=client,
            system_prompt=None,
            tools=[],
            tool_registry={},
            cache_tracker=tracker,
        )
        buffer = BytesIO()
        with Image.new("RGB", (2500, 1)) as image:
            image.save(buffer, format="PNG")
        wide = message.ImageURLPart(url=f"data:image/png;base64,{b64encode(buffer.getvalue()).decode()}", frozen=True)
        remote = message.ImageURLPart(url="https://example.com/image.png")
        first = message.UserMessage(parts=[wide, *([remote] * 19)])
        last = remote if last_image_valid else message.ImageURLPart(url="data:image/png;base64,invalid")
        report = None
        try:
            for user_message, cached in [(first, 40_000), (message.UserMessage(parts=[last]), 0)]:
                harness.session.append_history([user_message])
                client.enqueue(
                    message.AssistantMessage(
                        parts=[], stop_reason="stop", usage=_make_usage(cached, input_tokens=50_000)
                    )
                )
                async for event in StepExecutor(context).run():
                    if isinstance(event, events.UsageEvent):
                        report = tracker.update(event.usage)
        finally:
            await anthropic.client.close()

        assert report is not None
        if protocol is llm_param.LLMClientProtocol.ANTHROPIC and last_image_valid:
            assert "message prefix changed" in report.reason
        else:
            assert "likely server-side" in report.reason

    asyncio.run(_test())
