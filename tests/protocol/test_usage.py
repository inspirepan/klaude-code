# pyright: reportPrivateUsage=false
"""Property-based tests for llm.usage module."""

from typing import TYPE_CHECKING

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from klaude_code.protocol.models import Usage
from klaude_code.protocol.models.task_metadata import TaskMetadata

if TYPE_CHECKING:
    from klaude_code.protocol import llm_param


@pytest.mark.parametrize(("explicit_rate", "expected_write_price"), [(None, 0.0016), (7.0, 0.0018), (0.0, 0.0004)])
def test_cache_write_cost_uses_ttl_breakdown(explicit_rate: float | None, expected_write_price: float) -> None:
    from klaude_code.llm.usage import calculate_cost
    from klaude_code.protocol.llm_param import Cost

    usage = Usage(input_tokens=1100, cached_tokens=350, cache_write_tokens=400, cache_write_1h_tokens=200)
    calculate_cost(usage, Cost(input=3, cache_read=0.3, cache_write=2, cache_write_1h=explicit_rate))

    assert usage.input_cost == pytest.approx(0.00105)
    assert usage.cache_read_cost == pytest.approx(0.000105)
    assert usage.cache_write_cost == pytest.approx(expected_write_price)


def test_legacy_usage_defaults_to_existing_cache_write_rate_and_aggregates_with_new_usage() -> None:
    from klaude_code.llm.usage import calculate_cost
    from klaude_code.protocol.llm_param import Cost

    legacy = Usage.model_validate_json('{"input_tokens":100,"cache_write_tokens":50}')
    assert legacy.cache_write_1h_tokens == 0
    calculate_cost(legacy, Cost(input=3, cache_write=4))
    assert legacy.cache_write_cost == pytest.approx(0.0002)

    TaskMetadata.merge_usage(legacy, Usage(cache_write_tokens=40, cache_write_1h_tokens=30))
    assert legacy.cache_write_tokens == 90
    assert legacy.cache_write_1h_tokens == 30


# ============================================================================
# Strategy generators
# ============================================================================


@st.composite
def usage_instances(draw: st.DrawFn) -> Usage:
    """Generate Usage instances with valid token counts."""

    input_tokens = draw(st.integers(min_value=0, max_value=1_000_000))
    cached_tokens = draw(st.integers(min_value=0, max_value=input_tokens))
    output_tokens = draw(st.integers(min_value=0, max_value=1_000_000))
    reasoning_tokens = draw(st.integers(min_value=0, max_value=output_tokens))

    context_limit = draw(st.none() | st.integers(min_value=1, max_value=1_000_000))
    max_tokens = draw(st.none() | st.integers(min_value=1, max_value=100_000))
    context_size = draw(st.none() | st.integers(min_value=0, max_value=1_000_000))

    input_cost = draw(st.none() | st.floats(min_value=0, max_value=100, allow_nan=False))
    output_cost = draw(st.none() | st.floats(min_value=0, max_value=100, allow_nan=False))
    cache_read_cost = draw(st.none() | st.floats(min_value=0, max_value=100, allow_nan=False))
    cache_write_cost = draw(st.none() | st.floats(min_value=0, max_value=100, allow_nan=False))

    return Usage(
        input_tokens=input_tokens,
        cached_tokens=cached_tokens,
        output_tokens=output_tokens,
        reasoning_tokens=reasoning_tokens,
        context_limit=context_limit,
        max_tokens=max_tokens,
        context_size=context_size,
        input_cost=input_cost,
        output_cost=output_cost,
        cache_read_cost=cache_read_cost,
        cache_write_cost=cache_write_cost,
    )


@st.composite
def cost_configs(draw: st.DrawFn) -> "llm_param.Cost":
    """Generate Cost configurations."""
    from klaude_code.protocol.llm_param import Cost

    return Cost(
        input=draw(st.floats(min_value=0, max_value=100, allow_nan=False)),
        output=draw(st.floats(min_value=0, max_value=100, allow_nan=False)),
        cache_read=draw(st.floats(min_value=0, max_value=100, allow_nan=False)),
        cache_write=draw(st.floats(min_value=0, max_value=100, allow_nan=False)),
        currency=draw(st.sampled_from(["USD", "CNY"])),
    )


# ============================================================================
# Property-based tests
# ============================================================================


@given(usage=usage_instances(), cost_config=cost_configs())
@settings(max_examples=100, deadline=None)
def test_calculate_cost_non_negative(usage: Usage, cost_config: "llm_param.Cost") -> None:
    """Property: all calculated costs are non-negative."""
    from klaude_code.llm.usage import calculate_cost

    # Create a fresh usage to avoid mutation issues
    fresh_usage = Usage(
        input_tokens=usage.input_tokens,
        cached_tokens=usage.cached_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        output_tokens=usage.output_tokens,
        reasoning_tokens=usage.reasoning_tokens,
    )

    calculate_cost(fresh_usage, cost_config)

    if not any((fresh_usage.input_tokens, fresh_usage.cached_tokens, fresh_usage.output_tokens)):
        assert fresh_usage.input_cost is None
        assert fresh_usage.output_cost is None
        assert fresh_usage.cache_read_cost is None
        assert fresh_usage.cache_write_cost is None
        assert fresh_usage.total_cost is None
        return

    assert fresh_usage.input_cost is not None
    assert fresh_usage.output_cost is not None
    assert fresh_usage.cache_read_cost is not None
    assert fresh_usage.cache_write_cost is not None

    # Non-cached input tokens cost
    # Note: if cached_tokens > input_tokens (invalid state), cost could be negative
    # But we generate valid usage where cached_tokens <= input_tokens
    assert fresh_usage.input_cost >= 0
    assert fresh_usage.output_cost >= 0
    assert fresh_usage.cache_read_cost >= 0
    assert fresh_usage.cache_write_cost >= 0


@given(usage=usage_instances())
@settings(max_examples=50, deadline=None)
def test_calculate_cost_no_config_no_change(usage: Usage) -> None:
    """Property: None cost_config leaves usage unchanged."""
    from klaude_code.llm.usage import calculate_cost

    fresh_usage = Usage(
        input_tokens=usage.input_tokens,
        cached_tokens=usage.cached_tokens,
        output_tokens=usage.output_tokens,
    )

    original_input_cost = fresh_usage.input_cost
    original_output_cost = fresh_usage.output_cost

    calculate_cost(fresh_usage, None)

    assert fresh_usage.input_cost == original_input_cost
    assert fresh_usage.output_cost == original_output_cost


def test_empty_usage_zero_cost_is_unknown() -> None:
    usage = Usage(input_cost=0.0, output_cost=0.0, cache_read_cost=0.0, cache_write_cost=0.0)

    assert usage.total_cost is None


def test_token_usage_zero_cost_remains_known() -> None:
    usage = Usage(input_tokens=1, input_cost=0.0, output_cost=0.0, cache_read_cost=0.0, cache_write_cost=0.0)

    assert usage.total_cost == 0.0


def test_calculate_cost_includes_cache_write() -> None:
    from klaude_code.llm.usage import calculate_cost
    from klaude_code.protocol.llm_param import Cost

    usage = Usage(input_tokens=100, cached_tokens=20, cache_write_tokens=30, output_tokens=40)
    calculate_cost(usage, Cost(input=10, output=20, cache_read=1, cache_write=2))

    assert usage.input_cost == 0.0005
    assert usage.cache_read_cost == 0.00002
    assert usage.cache_write_cost == 0.00006
    assert usage.output_cost == 0.0008
    assert usage.total_cost is not None
    assert abs(usage.total_cost - 0.00138) < 1e-12


def test_usage_derived_token_properties_handle_inclusive_and_legacy_bedrock() -> None:
    inclusive = Usage(
        input_tokens=100,
        cached_tokens=60,
        cache_write_tokens=10,
        output_tokens=50,
        reasoning_tokens=15,
        context_limit=200_000,
        max_tokens=16_000,
    )
    assert inclusive.normalized_input_tokens == 100
    assert inclusive.net_input_tokens == 30
    assert inclusive.net_output_tokens == 35
    assert inclusive.effective_context_limit == 184_000

    legacy_bedrock = Usage(input_tokens=50, cached_tokens=80, cache_write_tokens=10, output_tokens=20)
    assert legacy_bedrock.normalized_input_tokens == 90
    assert legacy_bedrock.net_input_tokens == 50
    assert legacy_bedrock.net_output_tokens == 20
