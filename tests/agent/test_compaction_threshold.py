import pytest

from klaude_code.agent.compaction import CompactionConfig, should_compact_threshold
from klaude_code.protocol import llm_param


def _llm_config(*, context_limit: int, max_tokens: int | None) -> llm_param.LLMConfigParameter:
    return llm_param.LLMConfigParameter(
        protocol=llm_param.LLMClientProtocol.OPENAI,
        context_limit=context_limit,
        max_tokens=max_tokens,
    )


def test_threshold_compacts_when_estimated_input_exceeds_budget() -> None:
    assert (
        should_compact_threshold(
            config=CompactionConfig(reserve_tokens=200, keep_recent_tokens=1_000, max_summary_tokens=500),
            llm_config=_llm_config(context_limit=2_000, max_tokens=0),
            estimated_input_tokens=3_500,
        )
        is True
    )


def test_threshold_skips_when_estimated_input_below_budget() -> None:
    assert (
        should_compact_threshold(
            config=CompactionConfig(reserve_tokens=500, keep_recent_tokens=1_000, max_summary_tokens=500),
            llm_config=_llm_config(context_limit=6_000, max_tokens=0),
            estimated_input_tokens=1_050,
        )
        is False
    )


def test_threshold_subtracts_max_tokens_from_context_limit() -> None:
    # context_limit=200_000, default max_tokens=32_000 -> effective=168_000; threshold=168_000 - 16_384 = 151_616.
    assert (
        should_compact_threshold(
            config=CompactionConfig(reserve_tokens=16_384, keep_recent_tokens=20_000, max_summary_tokens=13_107),
            llm_config=_llm_config(context_limit=200_000, max_tokens=None),
            estimated_input_tokens=175_000,
        )
        is True
    )


def test_threshold_triggers_on_boundary() -> None:
    assert (
        should_compact_threshold(
            config=CompactionConfig(reserve_tokens=16_384, keep_recent_tokens=20_000, max_summary_tokens=13_107),
            llm_config=_llm_config(context_limit=200_000, max_tokens=None),
            estimated_input_tokens=151_616,
        )
        is True
    )
    assert (
        should_compact_threshold(
            config=CompactionConfig(reserve_tokens=16_384, keep_recent_tokens=20_000, max_summary_tokens=13_107),
            llm_config=_llm_config(context_limit=200_000, max_tokens=None),
            estimated_input_tokens=151_615,
        )
        is False
    )


@pytest.mark.parametrize(("estimated_input_tokens", "expected"), [(435_999, False), (436_000, True)])
def test_threshold_large_window_compacts_at_half_of_effective_window(
    estimated_input_tokens: int, expected: bool
) -> None:
    # context_limit > 512k reserves 50% of the effective window:
    # effective = 1_000_000 - 128_000 = 872_000; trigger at 872_000 * 0.5 = 436_000.
    assert (
        should_compact_threshold(
            llm_config=_llm_config(context_limit=1_000_000, max_tokens=128_000),
            estimated_input_tokens=estimated_input_tokens,
        )
        is expected
    )


@pytest.mark.parametrize(("estimated_input_tokens", "expected"), [(125_999, False), (126_000, True)])
def test_threshold_small_window_compacts_at_three_quarters_of_effective_window(
    estimated_input_tokens: int, expected: bool
) -> None:
    # context_limit <= 512k reserves 25% of the effective window:
    # effective = 200_000 - 32_000 (default max_tokens) = 168_000; trigger at 168_000 * 0.75 = 126_000.
    assert (
        should_compact_threshold(
            llm_config=_llm_config(context_limit=200_000, max_tokens=None),
            estimated_input_tokens=estimated_input_tokens,
        )
        is expected
    )
