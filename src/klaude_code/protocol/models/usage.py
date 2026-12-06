from datetime import datetime

from pydantic import BaseModel, Field, computed_field

from klaude_code.const import DEFAULT_MAX_TOKENS


class Usage(BaseModel):
    # Token usage (primary state)
    input_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    cache_write_1h_tokens: int = 0
    reasoning_tokens: int = 0
    output_tokens: int = 0

    # Context window tracking
    context_size: int | None = None
    context_limit: int | None = None
    max_tokens: int | None = None

    throughput_tps: float | None = None
    first_token_latency_ms: float | None = None
    cache_hit_rate: float | None = None

    # Cost (calculated from token counts and cost config)
    input_cost: float | None = None
    output_cost: float | None = None
    cache_read_cost: float | None = None
    cache_write_cost: float | None = None
    currency: str = "USD"
    response_id: str | None = None
    model_name: str = ""
    provider: str | None = None
    task_duration_s: float | None = None
    created_at: datetime = Field(default_factory=datetime.now)

    @computed_field
    @property
    def total_tokens(self) -> int:
        """Total tokens computed from input + output tokens."""
        return self.input_tokens + self.output_tokens

    @computed_field
    @property
    def total_cost(self) -> float | None:
        """Total cost computed from all known cost components."""
        costs = [self.input_cost, self.output_cost, self.cache_read_cost, self.cache_write_cost]
        non_none = [cost for cost in costs if cost is not None]
        if not non_none:
            return None
        total = sum(non_none)
        if total == 0 and not any(
            (
                self.input_tokens,
                self.cached_tokens,
                self.cache_write_tokens,
                self.output_tokens,
                self.reasoning_tokens,
            )
        ):
            return None
        return total

    @property
    def normalized_input_tokens(self) -> int:
        """Total prompt tokens across providers (handles legacy Bedrock non-inclusive records)."""
        cache_tokens = self.cached_tokens + self.cache_write_tokens
        if self.input_tokens < cache_tokens:
            return self.input_tokens + cache_tokens
        return self.input_tokens

    @property
    def net_input_tokens(self) -> int:
        """Non-cached input tokens; satisfies normalized_input_tokens == net_input_tokens + cache tokens."""
        cache_tokens = self.cached_tokens + self.cache_write_tokens
        if self.input_tokens < cache_tokens:
            return self.input_tokens
        return self.input_tokens - cache_tokens

    @property
    def net_output_tokens(self) -> int:
        """Net text output tokens excluding reasoning tokens."""
        return max(self.output_tokens - self.reasoning_tokens, 0)

    @property
    def effective_context_limit(self) -> int | None:
        """Context window available for prompt input after reserving max_tokens."""
        if self.context_limit is None or self.context_limit <= 0:
            return None
        limit = self.context_limit - (self.max_tokens or DEFAULT_MAX_TOKENS)
        return limit if limit > 0 else None

    @computed_field
    @property
    def context_usage_percent(self) -> float | None:
        """Context usage percentage computed from context_size / effective limit."""
        effective_limit = self.effective_context_limit
        if effective_limit is None or self.context_size is None:
            return None
        return (self.context_size / effective_limit) * 100


__all__ = ["Usage"]
