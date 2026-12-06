"""Prompt-suggestion generator (forked LLM query, cache-shared with main step).

After every task finishes, predict what the user might naturally type next.
Mirrors claude-code's promptSuggestion service: short single-step LLM call
with the main profile's system/tools/model/thinking, so the wire prefix
equals the parent step's wire prefix and cache read hits ~100%.

The model is instructed to reply with exactly ``[DONE]`` when it has nothing
worth suggesting; we filter that plus a small set of low-quality patterns
(evaluative, assistant-voice, formatting).
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass

from klaude_code.agent.agent_profile import AgentProfile
from klaude_code.agent.cache_safe import build_fork_call_param
from klaude_code.agent.compaction import fixed_thinking_budget
from klaude_code.agent.context_hygiene import ContextHygieneState
from klaude_code.agent.llm_request import request_auxiliary_text
from klaude_code.log import DebugType, log_debug
from klaude_code.prompts.prompt_suggestion import PROMPT_SUGGESTION_PROMPT
from klaude_code.protocol import message
from klaude_code.session.session import Session

# Reasoning models (for example gpt-5.4) may spend most of a tiny budget on
# thinking, leaving no visible suggestion text in the final output.
_MAX_SUGGESTION_TOKENS = 4096
_MIN_ASSISTANT_TURNS = 2

# Cache cold heuristic: if the parent response's own output + uncached input
# exceeds this, the fork has to re-process a lot of un-cached tokens too.
# Skip generation to avoid paying for it just to get a single suggestion.
_MAX_PARENT_UNCACHED_TOKENS = 10_000


@dataclass(frozen=True)
class PromptSuggestionResult:
    suggestion: str | None
    raw: str
    drop_reason: str | None = None


def should_suggest(session: Session) -> str | None:
    """Return a suppression reason or ``None`` when generation is allowed.

    Matches claude-code's guard chain:
    - Too early: <2 assistant turns.
    - Last assistant errored/aborted: do not suggest on unclear state.
    - Cache cold: parent response output + uncached input > 10k tokens.
    """
    history = session.conversation_history
    assistant_count = sum(1 for it in history if isinstance(it, message.AssistantMessage))
    if assistant_count < _MIN_ASSISTANT_TURNS:
        return "early_conversation"

    last_assistant: message.AssistantMessage | None = None
    for item in reversed(history):
        if isinstance(item, message.AssistantMessage):
            last_assistant = item
            break
    if last_assistant is None:
        return "no_assistant"
    if last_assistant.stop_reason in {"error", "aborted"}:
        return "last_response_error"

    usage = last_assistant.usage
    if usage is not None:
        # Cache-cold budget, matching claude-code's getParentCacheSuppressReason:
        # skip when the parent step had to do a lot of fresh (un-cached) work,
        # because the fork inherits similar cost.
        total_input = usage.normalized_input_tokens
        uncached = max(0, total_input - usage.cached_tokens) + usage.output_tokens
        if uncached > _MAX_PARENT_UNCACHED_TOKENS:
            return f"cache_cold(uncached={uncached})"
    return None


async def run_prompt_suggestion(
    *,
    session: Session,
    main_profile: AgentProfile,
    cancel: asyncio.Event | None = None,
    hygiene_state: ContextHygieneState | None = None,
) -> PromptSuggestionResult | None:
    """Ask the main LLM to predict the user's next prompt.

    Returns a result object after a successful model call, or ``None`` when the
    call/stream failed before a usable response was produced.

    The wire prefix uses the parent's current context projection, followed by
    a UserMessage with the suggestion instruction.
    tools/system/thinking come from ``main_profile`` — must not be changed
    here or cache will miss.
    """
    if cancel is not None and cancel.is_set():
        raise asyncio.CancelledError

    if fixed_thinking_budget(main_profile.llm_client.get_llm_config()) >= _MAX_SUGGESTION_TOKENS:
        return None

    call_param = build_fork_call_param(
        session=session,
        main_profile=main_profile,
        extra=[message.UserMessage(parts=[message.TextPart(text=PROMPT_SUGGESTION_PROMPT)])],
        hygiene_state=hygiene_state,
        max_tokens=_MAX_SUGGESTION_TOKENS,
    )

    try:
        output = await request_auxiliary_text(
            call_param,
            main_profile.llm_client,
            cancel=cancel,
            retry=False,
            strip=False,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log_debug(f"[PromptSuggestion] call failed: {exc}", debug_type=DebugType.RESPONSE)
        return None

    raw = output.text
    usage = output.usage
    if usage is not None:
        total = usage.normalized_input_tokens
        hit = (usage.cached_tokens / total) if total > 0 else 0.0
        log_debug(
            f"[PromptSuggestion] usage cache_hit={hit:.2%} "
            f"read={usage.cached_tokens} write={usage.cache_write_tokens} "
            f"input={usage.input_tokens} output={usage.output_tokens}",
            debug_type=DebugType.RESPONSE,
        )
    result = _finalize_result(raw)
    if result.suggestion is None and result.drop_reason == "done_or_empty":
        log_debug("[PromptSuggestion] filtered ([DONE] or empty)", raw, debug_type=DebugType.RESPONSE)
        return result
    if result.drop_reason is not None:
        log_debug(
            f"[PromptSuggestion] filtered ({result.drop_reason})",
            result.suggestion or result.raw,
            debug_type=DebugType.RESPONSE,
        )
        return result
    assert result.suggestion is not None
    log_debug("[PromptSuggestion] accepted", result.suggestion, debug_type=DebugType.RESPONSE)
    return result


_DONE_RE = re.compile(r"^\s*\[\s*done\s*\]\s*$", re.IGNORECASE)
_EVALUATIVE_RE = re.compile(
    r"\b(thanks?|thank you|looks good|sounds good|that works|that worked|nice|great|perfect|awesome|excellent)\b",
    re.IGNORECASE,
)
_ASSISTANT_VOICE_RE = re.compile(
    r"^(let me\b|i'?ll\b|i'?ve\b|i'?m\b|i can\b|i would\b|i think\b|i notice\b|here'?s\b|"
    r"here is\b|here are\b|that'?s\b|this is\b|this will\b|you can\b|you should\b|you could\b|"
    r"sure,|of course|certainly)",
    re.IGNORECASE,
)
_FORMATTING_RE = re.compile(r"[\n*]|\*\*")


def _normalize(raw: str) -> str | None:
    """Strip whitespace/quotes, collapse to single line, return None if empty or [DONE]."""
    text = raw.strip().strip("\"'`“”‘’")
    if not text:
        return None
    if _DONE_RE.match(text):
        return None
    return text


def _filter_reason(suggestion: str) -> str | None:
    """Return a filter reason for low-quality suggestions, or None to accept."""
    if _FORMATTING_RE.search(suggestion):
        return "has_formatting"
    if _EVALUATIVE_RE.search(suggestion):
        return "evaluative"
    if _ASSISTANT_VOICE_RE.match(suggestion):
        return "assistant_voice"
    return None


def _finalize_result(raw: str) -> PromptSuggestionResult:
    suggestion = _normalize(raw)
    if suggestion is None:
        return PromptSuggestionResult(suggestion=None, raw=raw, drop_reason="done_or_empty")

    reason = _filter_reason(suggestion)
    if reason is not None:
        return PromptSuggestionResult(suggestion=None, raw=raw, drop_reason=reason)

    return PromptSuggestionResult(suggestion=suggestion, raw=raw)
