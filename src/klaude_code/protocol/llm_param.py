import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from enum import Enum
from functools import lru_cache
from typing import Any, Literal, TypeGuard, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, field_validator
from pydantic.json_schema import JsonSchemaValue, SkipJsonSchema

from klaude_code.protocol.message import Message
from klaude_code.protocol.model_id import is_claude_model, is_deepseek_model, supports_adaptive_thinking

EffortLevel = Literal["off", "minimal", "low", "medium", "high", "xhigh", "max"]
EFFORT_LEVELS: tuple[EffortLevel, ...] = ("off", "minimal", "low", "medium", "high", "xhigh", "max")
_EFFORT_LEVEL_SET: frozenset[str] = frozenset(EFFORT_LEVELS)


def is_valid_effort(value: str) -> TypeGuard[EffortLevel]:
    """Return True when value is a recognized logical effort level."""
    return value in _EFFORT_LEVEL_SET


def clamp_effort(supported_efforts: Sequence[str], requested: str) -> EffortLevel | None:
    """Clamp requested effort to the nearest supported level (preferring higher, then lower)."""
    available = [level for level in supported_efforts if is_valid_effort(level)]
    if not available:
        return None
    if requested in available:
        return cast(EffortLevel, requested)
    if not is_valid_effort(requested):
        return available[0]

    requested_index = EFFORT_LEVELS.index(requested)
    for idx in range(requested_index, len(EFFORT_LEVELS)):
        candidate = EFFORT_LEVELS[idx]
        if candidate in available:
            return candidate
    for idx in range(requested_index - 1, -1, -1):
        candidate = EFFORT_LEVELS[idx]
        if candidate in available:
            return candidate
    return available[0]


def next_effort(supported_efforts: Sequence[str], current: str | None) -> EffortLevel | None:
    """Cycle to the next supported effort level, or return None when <=1 levels exist."""
    available = [level for level in supported_efforts if is_valid_effort(level)]
    if len(available) <= 1:
        return None
    if current in available:
        idx = available.index(cast(EffortLevel, current))
        return available[(idx + 1) % len(available)]
    if current is not None:
        clamped = clamp_effort(available, current)
        if clamped is not None:
            idx = available.index(clamped)
            return available[(idx + 1) % len(available)]
    return available[0]


def format_model_selector(
    model_name: str,
    *,
    provider: str | None = None,
    effort: str | None = None,
    default_effort: str | None = None,
    speed: str | None = None,
) -> str:
    """Format a canonical model selector: ``model[:effort][:speed][@provider]``."""
    parts = [model_name]
    if effort and effort != default_effort:
        parts.append(effort)
    if speed:
        parts.append(speed)
    selector = ":".join(parts)
    if provider:
        return f"{selector}@{provider}"
    return selector


class LLMClientProtocol(Enum):
    OPENAI = "openai"
    RESPONSES = "responses"
    OPENROUTER = "openrouter"
    ANTHROPIC = "anthropic"
    BEDROCK = "bedrock"
    CHATGPT_OAUTH = "chatgpt_oauth"
    GOOGLE = "google"


class FreeformToolFormat(BaseModel):
    type: Literal["grammar"] = "grammar"
    syntax: Literal["lark"] = "lark"
    definition: str


class ToolSchema(BaseModel):
    name: str
    type: Literal["function", "custom"] = "function"
    description: str
    parameters: JsonSchemaValue
    freeform_format: FreeformToolFormat | None = None


class Thinking(BaseModel):
    """
    Unified Thinking & Reasoning Configuration
    """

    # OpenAI Reasoning Style
    reasoning_effort: Literal["high", "medium", "low", "minimal", "none", "xhigh", "max"] | None = None
    reasoning_mode: Literal["standard", "pro"] | None = None
    reasoning_context: Literal["auto", "current_turn", "all_turns"] | None = None
    reasoning_summary: Literal["auto", "concise", "detailed"] | None = None

    # Claude/Gemini Thinking Style
    type: Literal["enabled", "disabled", "adaptive"] | None = None
    budget_tokens: int | None = None


_TIME_WINDOW_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})$")

_COST_PRICE_FIELDS = ("input", "output", "cache_read", "cache_write")


@lru_cache(maxsize=64)
def parse_time_window(window: str) -> tuple[int, int]:
    """Parse a "HH:MM-HH:MM" window into minutes-from-midnight bounds."""
    match = _TIME_WINDOW_PATTERN.match(window.strip())
    if match is None:
        raise ValueError(f"invalid time window {window!r}, expected 'HH:MM-HH:MM'")
    start_hour, start_minute, end_hour, end_minute = (int(group) for group in match.groups())
    if start_hour > 24 or end_hour > 24 or start_minute > 59 or end_minute > 59:
        raise ValueError(f"invalid time window {window!r}, hour must be 0-24 and minute 0-59")
    return start_hour * 60 + start_minute, end_hour * 60 + end_minute


class PeakCost(BaseModel):
    """Peak-hour price override, per million tokens.

    `windows` are local clock ranges in `timezone` (e.g. "09:00-12:00"); a
    window may cross midnight ("22:00-02:00"). A price left at 0 keeps the
    off-peak price of the parent `Cost`.
    """

    windows: list[str] = []
    timezone: str = "Asia/Shanghai"
    input: float = 0.0
    output: float = 0.0
    cache_read: float = 0.0
    cache_write: float = 0.0

    @field_validator("windows")
    @classmethod
    def _validate_windows(cls, windows: list[str]) -> list[str]:
        for window in windows:
            parse_time_window(window)
        return windows

    def is_active(self, when: datetime) -> bool:
        if not self.windows:
            return False
        try:
            local = when.astimezone(ZoneInfo(self.timezone))
        except (ZoneInfoNotFoundError, ValueError):
            # Missing tz database entry: fall back to the off-peak price.
            return False
        minutes = local.hour * 60 + local.minute
        for window in self.windows:
            start, end = parse_time_window(window)
            if start <= end:
                if start <= minutes < end:
                    return True
            elif minutes >= start or minutes < end:
                return True
        return False


class Cost(BaseModel):
    """Cost configuration per million tokens."""

    input: float = 0.0  # Input token price per million tokens
    output: float = 0.0  # Output token price per million tokens
    cache_read: float = 0.0  # Cache read price per million tokens
    cache_write: float = 0.0  # Cache write price per million tokens
    cache_write_1h: float | None = None  # 1-hour cache write price per million tokens
    currency: Literal["USD", "CNY"] = "USD"  # Currency for cost display
    peak: PeakCost | None = None  # Time-of-day price override (e.g. DeepSeek peak hours)

    def at(self, when: datetime | None = None) -> "Cost":
        """Return the price table in effect at `when` (defaults to now)."""
        if self.peak is None:
            return self
        if not self.peak.is_active(when or datetime.now(UTC)):
            return self
        overrides: dict[str, Any] = {"peak": None}
        for field in _COST_PRICE_FIELDS:
            price = getattr(self.peak, field)
            if price > 0:
                overrides[field] = price
        return self.model_copy(update=overrides)


class OpenRouterProviderRouting(BaseModel):
    """
    https://openrouter.ai/docs/features/provider-routing#json-schema-for-provider-preferences
    """

    allow_fallbacks: bool | None = None
    require_parameters: bool | None = None

    # Data collection setting: allow (default) or deny
    data_collection: Literal["deny", "allow"] | None = None

    # Provider lists
    order: list[str] | None = None
    only: list[str] | None = None
    ignore: list[str] | None = None

    # Quantization filters
    quantizations: list[Literal["int4", "int8", "fp4", "fp6", "fp8", "fp16", "bf16", "fp32", "unknown"]] | None = None

    # Sorting strategy when order is not specified
    sort: Literal["price", "throughput", "latency"] | None = None

    class MaxPrice(BaseModel):
        # USD price per million tokens (or provider-specific string); OpenRouter also
        # accepts other JSON types according to the schema, so Any covers that.
        prompt: float | str | Any | None = None
        completion: float | str | Any | None = None
        image: float | str | Any | None = None
        audio: float | str | Any | None = None
        request: float | str | Any | None = None

    max_price: MaxPrice | None = None

    class Experimental(BaseModel):
        # Placeholder for future experimental settings (no properties allowed in schema)
        pass

    experimental: Experimental | None = None


class LLMConfigProviderParameter(BaseModel):
    provider_name: str = ""
    protocol: LLMClientProtocol
    base_url: str | None = None
    api_key: str | None = None
    # AWS Bedrock configuration
    aws_access_key: str | None = None
    aws_secret_key: str | None = None
    aws_region: str | None = None
    aws_session_token: str | None = None
    aws_profile: str | None = None


# Credential fields that must never leave the process in a dump: the debug log
# writes LLM configs unconditionally and the viewer persists call options, so
# both exclude this set (see agent/runtime/llm.py, agent/llm_request.py).
LLM_CONFIG_SECRET_FIELDS: set[str] = {
    "api_key",
    "aws_access_key",
    "aws_secret_key",
    "aws_session_token",
}


class ModelSpeedOverride(BaseModel):
    """Speed tier override (e.g. fast / ultra) for a model."""

    fast_mode: bool = False
    service_tier: str | None = None
    model_id: str | None = None
    provider_routing: OpenRouterProviderRouting | None = None
    cost: Cost | None = None


class LLMConfigModelParameter(BaseModel):
    model_id: str | None = None
    disabled: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    context_limit: int | None = None

    # Anthropic output_config.effort (controls intelligence vs cost tradeoff)
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None

    # Ordered effort levels this model supports for interactive switching / clamping.
    supported_efforts: list[EffortLevel] = Field(default_factory=list)

    @field_validator("supported_efforts", mode="before")
    @classmethod
    def _normalize_supported_efforts(cls, value: Any) -> Any:
        # YAML 1.1 parses bare `off` as boolean False.
        if isinstance(value, list):
            return ["off" if item is False else item for item in cast(list[Any], value)]
        return value

    # OpenAI GPT-5 text verbosity (controls response length/detail)
    verbosity: Literal["low", "medium", "high", "max"] | None = None

    # Unified Thinking & Reasoning
    thinking: Thinking | None = None

    # OpenRouter Provider Routing Preferences
    provider_routing: OpenRouterProviderRouting | None = None

    # Fast mode: Anthropic speed="fast", OpenAI service_tier="priority"
    fast_mode: bool = False

    # Explicit upstream service tier (e.g. OpenAI "priority", "ultra", "flex").
    service_tier: str | None = None

    # Active named speed tier (e.g. "fast", "ultra"); None means standard.
    speed: str | None = None

    # Available named speed overrides for this model (e.g. {"fast": ..., "ultra": ...}).
    speeds: dict[str, ModelSpeedOverride] = Field(default_factory=dict)

    # Prompt cache retention window.
    # - "none": Do not request a retention tier or warm the prompt cache.
    # - "short" (default): Anthropic cache_control ttl=5m / OpenAI in-memory prompt cache
    # - "long": Anthropic cache_control ttl=1h / OpenAI extended prompt cache when supported
    cache_retention: Literal["none", "short", "long"] | None = None

    # Whether the model accepts image input. When False, image parts are
    # stripped from requests and replaced with text placeholders.
    supports_vision: bool = True

    # Cost configuration (USD per million tokens)
    cost: Cost | None = None

    @property
    def effective_effort(self) -> str | None:
        if self.thinking is not None and self.thinking.reasoning_effort is not None:
            if self.thinking.reasoning_effort == "none" and "off" in self.supported_efforts:
                return "off"
            return self.thinking.reasoning_effort
        if self.effort is not None:
            return self.effort
        if self.thinking is not None and self.thinking.type == "disabled" and "off" in self.supported_efforts:
            return "off"
        return None

    @property
    def effective_speed(self) -> str | None:
        if self.speed is not None:
            return self.speed
        if self.fast_mode:
            return "fast"
        return None


class LLMConfigParameter(LLMConfigProviderParameter, LLMConfigModelParameter):
    """
    Parameter support in config yaml

    When adding a new parameter, please also modify the following:
    - llm_parameter.py#apply_config_defaults
    - llm/*/client.py, handle the new parameter, e.g. add it to extra_body
    - ui/repl_display.py#display_welcome
    - config/list_models.py#display_models_and_providers
    - config/select_model.py#select_model_from_config
    """

    pass


class LLMCallParameter(LLMConfigModelParameter):
    """
    Parameters for a single agent call
    """

    # Agent
    input: list[Message]
    system: str | None = None
    tools: list[ToolSchema] | None = None
    session_id: str | None = None
    prompt_cache_key: str | None = None
    before_dispatch: SkipJsonSchema[Callable[[], None] | None] = Field(default=None, exclude=True, repr=False)


def apply_effort_to_config(config: LLMConfigParameter, effort: str) -> LLMConfigParameter:
    """Return a copy of ``config`` with logical ``effort`` mapped to protocol fields."""
    updated = config.model_copy(deep=True)
    target: EffortLevel | None
    if updated.supported_efforts:
        target = clamp_effort(updated.supported_efforts, effort)
    elif is_valid_effort(effort):
        target = effort
    else:
        return updated

    if target is None:
        return updated

    uses_anthropic_effort = updated.protocol in (
        LLMClientProtocol.ANTHROPIC,
        LLMClientProtocol.BEDROCK,
    ) or (updated.protocol == LLMClientProtocol.OPENROUTER and is_claude_model(updated.model_id))

    if uses_anthropic_effort:
        if target == "off":
            updated.effort = None
            updated.thinking = Thinking(type="disabled")
        else:
            if target in ("low", "medium", "high", "xhigh", "max"):
                updated.effort = target
            if is_deepseek_model(updated.model_id):
                updated.thinking = Thinking(type="enabled")
            elif updated.thinking is not None and updated.thinking.type == "disabled":
                updated.thinking = Thinking(
                    type="adaptive" if supports_adaptive_thinking(updated.model_id) else "enabled"
                )
        return updated

    thinking = updated.thinking.model_copy(deep=True) if updated.thinking is not None else Thinking()
    if target == "off":
        if updated.protocol in (
            LLMClientProtocol.RESPONSES,
            LLMClientProtocol.CHATGPT_OAUTH,
            LLMClientProtocol.OPENAI,
        ):
            thinking.type = None
            thinking.reasoning_effort = "none"
        else:
            thinking.type = "disabled"
            thinking.reasoning_effort = None
    else:
        if thinking.type == "disabled":
            thinking.type = None
        thinking.reasoning_effort = cast(
            Literal["high", "medium", "low", "minimal", "none", "xhigh", "max"],
            target,
        )
    updated.thinking = thinking
    updated.effort = None
    return updated


def apply_speed_to_config(config: LLMConfigParameter, speed: str | None) -> LLMConfigParameter:
    """Return a copy of ``config`` with a named speed override applied."""
    updated = config.model_copy(deep=True)
    if not speed:
        return updated
    override = updated.speeds.get(speed)
    if override is None:
        return updated

    updated.speed = speed
    if override.service_tier is not None:
        updated.service_tier = override.service_tier
    if override.fast_mode or override.service_tier is not None:
        updated.fast_mode = True
    if override.model_id is not None:
        updated.model_id = override.model_id
    if override.provider_routing is not None:
        updated.provider_routing = override.provider_routing.model_copy(deep=True)
    if override.cost is not None:
        updated.cost = override.cost.model_copy(deep=True)
    return updated
