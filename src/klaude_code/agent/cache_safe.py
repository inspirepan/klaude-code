"""Cache-safe LLM request construction for forked queries.

A forked LLM query (compact, handoff, side question, rewind summary, prompt
suggestion) piggy-backs on the parent session's provider prompt cache. The
provider cache key is composed of:

- system prompt
- tools (schema)
- model id
- thinking config
- messages prefix (byte-identical)

:func:`build_fork_call_param` centralizes all of those invariants so callers
cannot accidentally drop ``tools``, forget ``prompt_cache_key``, or diverge
from the parent's wire prefix.
"""

from __future__ import annotations

from collections.abc import Sequence

from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.context_hygiene import ContextHygieneState, project_context_history
from klaude_code.llm import LLMClientABC
from klaude_code.protocol import events, llm_param, message
from klaude_code.protocol.models import Usage
from klaude_code.session import Session


def build_fork_call_param(
    *,
    session: Session,
    main_profile: AgentProfile,
    extra: Sequence[message.HistoryEvent],
    prefix_messages: Sequence[message.HistoryEvent] | None = None,
    hygiene_state: ContextHygieneState | None = None,
    max_tokens: int | None = None,
) -> llm_param.LLMCallParameter:
    """Build an LLMCallParameter whose prefix matches the parent request's prompt cache key."""
    prefix = (
        prefix_messages
        if prefix_messages is not None
        else project_context_history(session.get_llm_history(), state=hygiene_state)
    )
    input_messages = [m for m in (*prefix, *extra) if isinstance(m, message.Message)]
    call_param = llm_param.LLMCallParameter(
        input=input_messages,
        system=main_profile.system_prompt,
        session_id=session.id,
        prompt_cache_key=session.prompt_cache_key,
    )
    # Must match the parent request; tools=[] would bust the provider prompt cache.
    call_param.tools = main_profile.tools
    if max_tokens is not None:
        call_param.max_tokens = max_tokens
    return call_param


def is_cache_sharable(main_profile: AgentProfile, secondary_client: LLMClientABC) -> bool:
    """Return True when ``secondary_client``'s request will hit ``main_profile``'s prompt cache."""
    main_cfg = main_profile.llm_client.get_llm_config()
    other_cfg = secondary_client.get_llm_config()
    cache_fields = (
        "model_id",
        "provider_name",
        "protocol",
        "base_url",
        "provider_routing",
        "thinking",
        "effort",
        "verbosity",
        "fast_mode",
        "supports_vision",
    )
    return all(getattr(main_cfg, field, None) == getattr(other_cfg, field, None) for field in cache_fields) and (
        getattr(main_cfg, "cache_retention", None) or "short"
    ) == (getattr(other_cfg, "cache_retention", None) or "short")


def build_fork_cache_event(
    *, session_id: str, fork_label: str, usage: Usage | None, fallback_used: bool
) -> events.ForkCacheHitRateEvent:
    """Construct a ForkCacheHitRateEvent for a completed fork request."""
    if usage is None:
        return events.ForkCacheHitRateEvent(
            session_id=session_id,
            fork_label=fork_label,
            cache_read_tokens=0,
            cache_creation_tokens=0,
            input_tokens=0,
            cache_hit_rate=0.0,
            fallback_used=fallback_used,
        )
    total = usage.normalized_input_tokens
    hit_rate = usage.cached_tokens / total if total > 0 else 0.0
    return events.ForkCacheHitRateEvent(
        session_id=session_id,
        fork_label=fork_label,
        cache_read_tokens=usage.cached_tokens,
        cache_creation_tokens=usage.cache_write_tokens,
        input_tokens=usage.net_input_tokens,
        cache_hit_rate=hit_rate,
        fallback_used=fallback_used,
    )
