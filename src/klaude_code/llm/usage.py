from __future__ import annotations

import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from klaude_code.const import THROUGHPUT_MIN_DURATION_SEC
from klaude_code.llm.client import LLMStreamABC
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.models import Usage

if TYPE_CHECKING:
    from openai.types import CompletionUsage


def cache_read_rate(cost: llm_param.Cost) -> float:
    return cost.cache_read or cost.input


def cache_write_rate(cost: llm_param.Cost, *, one_hour: bool = False) -> float:
    if one_hour:
        return cost.cache_write_1h if cost.cache_write_1h is not None else 2 * cost.input
    return cost.cache_write or cost.input


def calculate_cost(usage: Usage, cost_config: llm_param.Cost | None, *, at: datetime | None = None) -> None:
    """Calculate and set cost fields on usage based on cost configuration.

    Note: input_tokens includes cached_tokens and cache_write_tokens, so we subtract
    both to get the actual non-cached input tokens for cost calculation.

    `at` is the moment the request was made; it selects the peak or off-peak
    price for models with time-of-day pricing.
    """
    if cost_config is None:
        return
    if not any((usage.input_tokens, usage.cached_tokens, usage.cache_write_tokens, usage.output_tokens)):
        return

    cost_config = cost_config.at(at)

    # Set currency
    usage.currency = cost_config.currency

    # Non-cached input tokens cost
    non_cached_input = max(0, usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens)
    usage.input_cost = (non_cached_input / 1_000_000) * cost_config.input

    # Output tokens cost (includes reasoning tokens)
    usage.output_cost = (usage.output_tokens / 1_000_000) * cost_config.output

    # Cache read cost
    usage.cache_read_cost = (usage.cached_tokens / 1_000_000) * cache_read_rate(cost_config)

    # Cache write cost
    one_hour_tokens = max(0, min(usage.cache_write_1h_tokens, usage.cache_write_tokens))
    five_minute_tokens = usage.cache_write_tokens - one_hour_tokens
    one_hour_price = cache_write_rate(cost_config, one_hour=True)
    five_minute_price = cache_write_rate(cost_config)
    usage.cache_write_cost = (five_minute_tokens * five_minute_price + one_hour_tokens * one_hour_price) / 1_000_000


class MetadataTracker:
    """Tracks timing and metadata for LLM responses."""

    def __init__(self, cost_config: llm_param.Cost | None = None) -> None:
        self._request_start_time: float = time.time()
        self._first_token_time: float | None = None
        self._last_token_time: float | None = None
        self._usage = Usage()
        self._cost_config = cost_config

    def record_token(self) -> None:
        """Record a token arrival, updating first/last token times."""
        now = time.time()
        if self._first_token_time is None:
            self._first_token_time = now
        self._last_token_time = now

    def set_usage(self, usage: Usage) -> None:
        """Set the usage information."""
        preserved = {
            "response_id": self._usage.response_id,
            "model_name": self._usage.model_name,
            "provider": self._usage.provider,
            "task_duration_s": self._usage.task_duration_s,
            "created_at": self._usage.created_at,
        }
        self._usage = usage.model_copy(update=preserved)

    def set_model_name(self, model_name: str) -> None:
        """Set the model name."""
        self._usage.model_name = model_name

    def set_provider(self, provider: str) -> None:
        """Set the provider name."""
        self._usage.provider = provider

    def set_response_id(self, response_id: str | None) -> None:
        """Set the response ID."""
        self._usage.response_id = response_id

    def finalize(self) -> Usage:
        """Finalize and return the usage item with calculated performance metrics."""
        if self._first_token_time is not None:
            self._usage.first_token_latency_ms = (self._first_token_time - self._request_start_time) * 1000

            if self._last_token_time is not None and self._usage.output_tokens > 0:
                time_duration = self._last_token_time - self._request_start_time
                if time_duration >= THROUGHPUT_MIN_DURATION_SEC:
                    self._usage.throughput_tps = self._usage.output_tokens / time_duration

        # Calculate cost if config is available; price by request start time so a
        # long response is billed at the tier it started in.
        calculate_cost(
            self._usage,
            self._cost_config,
            at=datetime.fromtimestamp(self._request_start_time, tz=UTC),
        )

        return self._usage

    @property
    def usage(self) -> Usage:
        return self._usage


def error_stream_items(
    metadata_tracker: MetadataTracker,
    *,
    error: str,
    response_id: str | None = None,
) -> list[message.LLMStreamItem]:
    metadata_tracker.set_response_id(response_id)
    metadata = metadata_tracker.finalize()
    return [
        message.StreamErrorItem(error=error),
        message.AssistantMessage(parts=[], response_id=response_id, usage=metadata, stop_reason="error"),
    ]


class ErrorLLMStream(LLMStreamABC):
    """LLMStream implementation for error scenarios."""

    def __init__(self, items: list[message.LLMStreamItem]) -> None:
        self._items = list(items)

    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        return self._iterate()

    async def _iterate(self) -> AsyncGenerator[message.LLMStreamItem]:
        for item in self._items:
            yield item

    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


def error_llm_stream(
    metadata_tracker: MetadataTracker,
    *,
    error: str,
    response_id: str | None = None,
) -> ErrorLLMStream:
    """Create an LLMStream that yields error items."""
    items = error_stream_items(metadata_tracker, error=error, response_id=response_id)
    return ErrorLLMStream(items)


def convert_usage(
    usage: CompletionUsage,
    context_limit: int | None = None,
    max_tokens: int | None = None,
) -> Usage:
    """Convert OpenAI CompletionUsage to internal Usage

    context_token is set to total_tokens from the API response,
    representing the actual context window usage for this step.
    """
    completion_details = usage.completion_tokens_details
    prompt_details = usage.prompt_tokens_details

    return Usage(
        input_tokens=usage.prompt_tokens,
        cached_tokens=(prompt_details.cached_tokens if prompt_details else 0) or 0,
        cache_write_tokens=(getattr(prompt_details, "cache_write_tokens", 0) if prompt_details else 0) or 0,
        reasoning_tokens=(completion_details.reasoning_tokens if completion_details else 0) or 0,
        output_tokens=usage.completion_tokens,
        context_size=usage.total_tokens,
        context_limit=context_limit,
        max_tokens=max_tokens,
    )
