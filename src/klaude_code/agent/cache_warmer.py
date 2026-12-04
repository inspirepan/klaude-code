from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict

from klaude_code.agent.llm_request import LLMRequestRecord
from klaude_code.const import BEDROCK_USE_CONVERSE_STREAM
from klaude_code.llm import LLMClientABC
from klaude_code.llm.usage import cache_read_rate, cache_write_rate
from klaude_code.log import DebugType, log_debug
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.model_id import (
    is_gpt5_plus_model,
    supports_extended_prompt_cache,
    supports_prompt_cache_options_ttl,
)
from klaude_code.protocol.models import Usage
from klaude_code.protocol.models.cache_warming import CacheWarmingMode, CacheWarmingPhase, CacheWarmingStatus
from klaude_code.session import Session

MAX_WARMING_AGE_S = 60 * 60
MAX_IDLE_WARMING_AGE_S = 30 * 60
CACHE_WARMING_MIN_EXPECTED_SAVINGS = 0.05
IDLE_CONTINUATION_PROBABILITY = 0.15

_ANTHROPIC_PROTOCOLS = {llm_param.LLMClientProtocol.ANTHROPIC, llm_param.LLMClientProtocol.BEDROCK}


class CacheWarmingDecision(BaseModel):
    phase: CacheWarmingPhase
    warm_cost: float
    miss_cost: float
    continuation_probability: float
    expected_savings: float
    economics_available: bool
    action: Literal["warm", "stop"]


class _ActiveRun(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    client: LLMClientABC
    config: llm_param.LLMConfigParameter
    param: llm_param.LLMCallParameter
    is_current: Callable[[], bool]
    previous_usage: Usage | None
    started_at: float
    ttl_s: float
    delay_s: float
    phase: CacheWarmingPhase = "streaming"
    next_warm_at: float
    refresh_deadline_at: float
    refreshing: bool = False


class _RefreshStopped(Exception):
    """The request became obsolete during provider payload preparation."""


def get_cache_warming_delay_s(ttl_s: float) -> float | None:
    if ttl_s <= 10.0:
        return None
    return max(1.0, math.floor(min(ttl_s * 0.9, ttl_s - 10.0)))


def get_prompt_cache_ttl_s(llm_config: llm_param.LLMConfigParameter, param: llm_param.LLMCallParameter) -> float | None:
    retention = param.cache_retention or llm_config.cache_retention
    if retention == "none":
        return None
    if llm_config.protocol in _ANTHROPIC_PROTOCOLS:
        # Only the Bedrock Messages path sends the Anthropic TTL and supports per-call retries.
        if llm_config.protocol == llm_param.LLMClientProtocol.BEDROCK and BEDROCK_USE_CONVERSE_STREAM:
            return None
        return 3600.0 if retention == "long" else 300.0
    if llm_config.protocol != llm_param.LLMClientProtocol.RESPONSES:
        return None
    if llm_config.base_url and "volces.com" in llm_config.base_url.lower():
        return None
    if llm_config.base_url and not llm_config.is_azure and urlsplit(llm_config.base_url).hostname != "api.openai.com":
        return None
    model_id = param.model_id or llm_config.model_id
    model = (model_id or "").lower().rsplit("/", 1)[-1]
    if not (is_gpt5_plus_model(model) or model.startswith(("gpt-4o", "gpt-4.1", "o1", "o3", "o4"))):
        return None
    from klaude_code.llm.openai_responses.prompt_cache import build_prompt_cache_payload

    payload = build_prompt_cache_payload(model_id, retention)
    if payload.get("prompt_cache_retention") == "24h":
        return 86400.0 if supports_extended_prompt_cache(model_id) else None
    if supports_prompt_cache_options_ttl(model_id) or model.split(":", 1)[0] in {"gpt-5.5", "gpt-5.5-pro"}:
        return 1800.0
    return 300.0


def is_replayable(llm_config: llm_param.LLMConfigParameter, param: llm_param.LLMCallParameter) -> bool:
    thinking = param.thinking if param.thinking is not None else llm_config.thinking
    if llm_config.protocol not in _ANTHROPIC_PROTOCOLS or thinking is None:
        return True
    if thinking.type in {"adaptive", "disabled"}:
        return True
    return thinking.type != "enabled" and thinking.budget_tokens is None


def _replay_output_token_cap(protocol: llm_param.LLMClientProtocol) -> int:
    # Responses requires at least 16 output tokens.
    return 16 if protocol == llm_param.LLMClientProtocol.RESPONSES else 1


def evaluate(
    llm_config: llm_param.LLMConfigParameter,
    param: llm_param.LLMCallParameter,
    usage: Usage | None,
    *,
    phase: CacheWarmingPhase,
    at: datetime | None = None,
) -> CacheWarmingDecision:
    prompt_tokens = max(usage.input_tokens, usage.cached_tokens + usage.cache_write_tokens) if usage is not None else 0
    price = llm_config.cost.at(at) if llm_config.cost is not None else None
    economics_available = False
    miss_cost = warm_cost = 0.0
    if prompt_tokens > 0 and price is not None and price.currency == "USD":
        retention = param.cache_retention or llm_config.cache_retention
        read_rate = cache_read_rate(price)
        miss_rate = cache_write_rate(
            price, one_hour=retention == "long" and llm_config.protocol in _ANTHROPIC_PROTOCOLS
        )
        output_rate = price.output
        economics_available = all(math.isfinite(rate) and rate > 0 for rate in (read_rate, miss_rate, output_rate))
        if economics_available:
            miss_cost = max(0.0, (miss_rate - read_rate) * prompt_tokens / 1_000_000)
            warm_cost = (
                read_rate * prompt_tokens + output_rate * _replay_output_token_cap(llm_config.protocol)
            ) / 1_000_000
    continuation_probability = IDLE_CONTINUATION_PROBABILITY if phase == "idle" else 1.0
    expected_savings = continuation_probability * miss_cost - warm_cost
    return CacheWarmingDecision(
        phase=phase,
        warm_cost=warm_cost,
        miss_cost=miss_cost,
        continuation_probability=continuation_probability,
        expected_savings=expected_savings,
        economics_available=economics_available,
        action="warm" if economics_available and expected_savings >= CACHE_WARMING_MIN_EXPECTED_SAVINGS else "stop",
    )


def _decision_stop_reason(decision: CacheWarmingDecision) -> str | None:
    if not decision.economics_available:
        return "cache economics unavailable"
    if decision.action == "stop":
        return "expected savings below threshold"
    return None


class CacheWarmer:
    """Keep one real request's prompt cache alive within a fixed safety window."""

    def __init__(
        self,
        session: Session,
        get_mode: Callable[[], CacheWarmingMode],
        *,
        now_fn: Callable[[], float] = time.time,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._session = session
        self._get_mode = get_mode
        self._now = now_fn
        self._sleep = sleep_fn
        self._run: _ActiveRun | None = None
        self._task: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._reason = "waiting for first request"

    @property
    def status(self) -> CacheWarmingStatus:
        mode = self._get_mode()
        run = self._run
        if mode == "off":
            return CacheWarmingStatus(mode=mode, state="inactive", reason="cache warming disabled")
        if run is None:
            return CacheWarmingStatus(mode=mode, state="inactive", reason=self._reason)
        reason = self._invalid_reason(run)
        if reason is None and not run.refreshing and self._now() > run.refresh_deadline_at:
            reason = "cache refresh deadline missed"
        decision = self._evaluate(run)
        if reason is None and not run.refreshing:
            reason = _decision_stop_reason(decision)
        return CacheWarmingStatus(
            mode=mode,
            phase=run.phase,
            state="inactive" if reason else ("refreshing" if run.refreshing else "scheduled"),
            reason=reason,
            expected_savings=decision.expected_savings if decision.economics_available else None,
            next_warm_in_s=max(0.0, run.next_warm_at - self._now()) if not reason and not run.refreshing else None,
        )

    def start(self, client: LLMClientABC, param: llm_param.LLMCallParameter, *, is_current: Callable[[], bool]) -> None:
        self.cancel("waiting for first request")
        if self._get_mode() == "off":
            self._reason = "cache warming disabled"
            return
        config = client.get_llm_config()
        if not is_replayable(config, param):
            self._reason = "request cannot be replayed safely"
            return
        ttl_s = get_prompt_cache_ttl_s(config, param)
        delay_s = get_cache_warming_delay_s(ttl_s) if ttl_s is not None else None
        if ttl_s is None or delay_s is None:
            self._reason = (
                "request disabled prompt caching"
                if (param.cache_retention or config.cache_retention) == "none"
                else "cache lifetime unavailable"
            )
            return
        started_at = self._now()
        if delay_s > MAX_WARMING_AGE_S:
            self._reason = "one-hour safety limit reached"
            return
        from klaude_code.llm.input_common import apply_config_defaults

        snapshot = apply_config_defaults(param.model_copy(), config).model_copy(deep=True)
        next_warm_at = started_at + delay_s
        run = _ActiveRun(
            client=client,
            config=config,
            param=snapshot,
            is_current=is_current,
            previous_usage=self._session.last_request_usage,
            started_at=started_at,
            ttl_s=ttl_s,
            delay_s=delay_s,
            next_warm_at=next_warm_at,
            refresh_deadline_at=next_warm_at + (ttl_s - delay_s) / 2,
        )
        self._run = run
        task = asyncio.create_task(self._warm(run))
        self._task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_agent_settled(self) -> None:
        run = self._run
        if run is None:
            return
        if self._get_mode() != "always":
            self.cancel("agent run settled")
            return
        run.phase = "idle"
        if (reason := self._invalid_reason(run)) or (
            not run.refreshing and (reason := _decision_stop_reason(self._evaluate(run)))
        ):
            self.cancel(reason)

    def cancel(self, reason: str = "inactive") -> None:
        task = self._task
        self._run = None
        self._task = None
        self._reason = reason
        if task is not None and not task.done():
            task.cancel()

    async def stop(self, reason: str = "inactive") -> None:
        self.cancel(reason)
        await asyncio.gather(*self._tasks, return_exceptions=True)

    def _evaluate(self, run: _ActiveRun) -> CacheWarmingDecision:
        usage = self._session.last_request_usage
        if usage is run.previous_usage:
            usage = None
        return evaluate(run.config, run.param, usage, phase=run.phase, at=datetime.fromtimestamp(self._now(), UTC))

    def _invalid_reason(self, run: _ActiveRun) -> str | None:
        mode = self._get_mode()
        if mode == "off":
            return "cache warming disabled"
        if mode == "streaming" and run.phase == "idle":
            return "agent run settled"
        if run.client.get_llm_config() is not run.config:
            return "model changed"
        if not run.is_current():
            return "conversation context changed"
        usage = self._session.last_request_usage
        previous = run.previous_usage
        # Responses may populate the cache silently on the first request.
        if (
            usage is not None
            and usage is not previous
            and usage.cached_tokens <= 0
            and usage.cache_write_tokens <= 0
            and (
                run.config.protocol in _ANTHROPIC_PROTOCOLS
                or (
                    previous is not None
                    and (usage.provider, usage.model_name) == (previous.provider, previous.model_name)
                )
            )
        ):
            return "request did not establish a prompt cache"
        age_limit = MAX_IDLE_WARMING_AGE_S if run.phase == "idle" else MAX_WARMING_AGE_S
        safety_deadline_at = run.started_at + age_limit
        if run.next_warm_at > safety_deadline_at or self._now() >= safety_deadline_at:
            return "30-minute idle safety limit reached" if run.phase == "idle" else "one-hour safety limit reached"
        return None

    async def _warm(self, run: _ActiveRun) -> None:
        reason = "cache refresh failed"
        try:
            while True:
                await self._sleep(max(0.0, run.next_warm_at - self._now()))
                if self._now() < run.next_warm_at:
                    continue
                reason = await self._refresh(run)
                if reason is not None:
                    return
                if reason := self._invalid_reason(run):
                    return
        except Exception as exc:
            reason = "cache refresh failed"
            log_debug(f"Cache warm failed: {type(exc).__name__}: {exc}", debug_type=DebugType.EXECUTION)
        finally:
            if self._run is run:
                self._run = None
                self._task = None
                self._reason = reason or "inactive"

    async def _refresh(self, run: _ActiveRun) -> str | None:
        dispatched_at = self._now()

        def before_dispatch() -> None:
            nonlocal dispatched_at
            if self._run is not run:
                raise _RefreshStopped("conversation context changed")
            dispatched_at = self._now()
            if dispatched_at > run.refresh_deadline_at:
                raise _RefreshStopped("cache refresh deadline missed")
            if reason := self._invalid_reason(run):
                raise _RefreshStopped(reason)
            if reason := _decision_stop_reason(self._evaluate(run)):
                raise _RefreshStopped(reason)

        record = LLMRequestRecord(kind="cache_warm", label=None, client=run.client)
        completed = False
        error: str | None = None
        try:
            before_dispatch()
            param = run.param.model_copy(deep=True)
            param.max_tokens = _replay_output_token_cap(run.config.protocol)
            param.before_dispatch = before_dispatch
            run.refreshing = True
            record.start(param)
            before_dispatch()
            stream = await run.client.call(param)
            async with aclosing(stream.__aiter__()) as items:
                async for item in items:
                    record.observe(item)
                    if isinstance(item, message.StreamErrorItem):
                        error = error or item.error or "cache refresh failed"
                    elif isinstance(item, message.AssistantMessage):
                        completed = item.stop_reason not in {"error", "aborted"}
        except _RefreshStopped as exc:
            return str(exc)
        except Exception as exc:
            error = error or f"{type(exc).__name__}: {exc}"

        succeeded = completed and error is None
        record.close(status="completed" if succeeded else "error", error=error)
        entry = record.freeze()
        if succeeded or entry.usage is not None:
            self._session.append_history([entry])
        if not succeeded:
            if error is not None:
                log_debug(f"Cache warm failed: {error}", debug_type=DebugType.EXECUTION)
            return "cache refresh failed"
        if entry.usage is None:
            return "cache warm usage unavailable"
        if entry.usage.cached_tokens <= 0:
            return "cache warm did not hit cache"
        if self._run is not run:
            return "conversation context changed"
        # The provider reads the cache at dispatch, before the output stream finishes.
        run.next_warm_at = dispatched_at + run.delay_s
        run.refresh_deadline_at = run.next_warm_at + (run.ttl_s - run.delay_s) / 2
        run.refreshing = False
        return None
