"""Model identification utilities.

Centralised helpers that identify model families by name pattern.
This module lives in ``protocol`` so that both ``llm`` and ``config``
layers can import it without violating the layered-architecture contract.
"""

# -- Anthropic ----------------------------------------------------------------


def is_opus_47_model(model_name: str | None) -> bool:
    """Check if the model is Claude Opus 4.7."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    return "opus-4-7" in model_lower or "opus-4.7" in model_lower


def is_opus_48_model(model_name: str | None) -> bool:
    """Check if the model is Claude Opus 4.8."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    return "opus-4-8" in model_lower or "opus-4.8" in model_lower


def is_opus_46_model(model_name: str | None) -> bool:
    """Check if the model is Claude Opus 4.6."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    return "opus-4-6" in model_lower or "opus-4.6" in model_lower


def is_opus_5_model(model_name: str | None) -> bool:
    """Check if the model is Claude Opus 5."""
    if not model_name:
        return False
    return "opus-5" in model_name.lower()


def is_sonnet_46_model(model_name: str | None) -> bool:
    """Check if the model is Claude Sonnet 4.6."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    return "sonnet-4-6" in model_lower or "sonnet-4.6" in model_lower


def is_sonnet_5_model(model_name: str | None) -> bool:
    """Check if the model is Claude Sonnet 5 or a later 5.x release.

    Substring match on "sonnet-5", so it also covers Claude Sonnet 5.5
    (`claude-sonnet-5-5`); same-generation bumps only touch the YAML.
    """
    if not model_name:
        return False
    model_lower = model_name.lower()
    return "sonnet-5" in model_lower


def is_haiku_5_model(model_name: str | None) -> bool:
    """Check if the model is Claude Haiku 5.x, including provider-prefixed IDs."""
    if not model_name:
        return False
    return "haiku-5" in model_name.lower()


def is_fable_5_model(model_name: str | None) -> bool:
    """Check if the model is Claude Fable 5."""
    if not model_name:
        return False
    return "fable-5" in model_name.lower()


def supports_adaptive_thinking(model_name: str | None) -> bool:
    """Check if the model supports adaptive thinking."""
    return (
        is_opus_47_model(model_name)
        or is_opus_48_model(model_name)
        or is_opus_46_model(model_name)
        or is_opus_5_model(model_name)
        or is_sonnet_46_model(model_name)
        or is_sonnet_5_model(model_name)
        or is_haiku_5_model(model_name)
        or is_fable_5_model(model_name)
    )


def model_supports_temperature(model_name: str | None) -> bool:
    """Check if the model accepts sampling temperature.

    Haiku 5.x, Sonnet 5.x, Fable 5.x and Opus 4.7+ reject non-default sampling parameters.
    Gemini 4 ignores sampling parameters, so omit them as well.
    """
    return not (
        is_opus_47_model(model_name)
        or is_opus_48_model(model_name)
        or is_opus_5_model(model_name)
        or is_sonnet_5_model(model_name)
        or is_haiku_5_model(model_name)
        or is_fable_5_model(model_name)
        or is_gemini4_model(model_name)
    )


def is_claude_model(model_name: str | None) -> bool:
    """Return True if the model name represents an Anthropic Claude model (OpenRouter prefix)."""
    return model_name is not None and model_name.startswith("anthropic/claude")


def model_supports_eager_input_streaming(model_name: str | None) -> bool:
    """Check if the model supports the eager_input_streaming tool parameter.

    Opus 4.6+, Sonnet 4.6+ and Haiku 5.x accept this field.
    """
    return (
        is_opus_46_model(model_name)
        or is_opus_48_model(model_name)
        or is_opus_5_model(model_name)
        or is_sonnet_46_model(model_name)
        or is_sonnet_5_model(model_name)
        or is_haiku_5_model(model_name)
        or is_opus_47_model(model_name)
    )


def is_deepseek_model(model_name: str | None) -> bool:
    """Return True if the model name represents a DeepSeek model."""
    return model_name is not None and model_name.startswith("deepseek-")


def is_kimi_model(model_name: str | None) -> bool:
    """Return True if the model name represents a Kimi model."""
    return model_name is not None and "kimi" in model_name.lower()


def model_supports_unsigned_thinking(model_name: str | None) -> bool:
    """Check if the model supports thinking blocks without signature (e.g., kimi, deepseek)."""
    return is_kimi_model(model_name) or is_deepseek_model(model_name)


# -- OpenAI / Responses -------------------------------------------------------


def is_gpt_model_any(model_name: str | None) -> bool:
    """Return True if the model name contains a GPT model identifier."""
    return model_name is not None and "gpt-" in model_name.lower()


def is_gpt5_model(model_name: str | None) -> bool:
    """Check if the model is any GPT-5 variant."""
    if not model_name:
        return False
    return "gpt-5" in model_name.lower()


def is_gpt6_model(model_name: str | None) -> bool:
    """Check if the model is any GPT-6 variant."""
    if not model_name:
        return False
    return "gpt-6" in model_name.lower()


def is_gpt5_plus_model(model_name: str | None) -> bool:
    """Check if the model is GPT-5 or a newer GPT generation.

    Call sites care about the conventions these generations share -- the
    apply_patch diff tool set, the GPT system prompt, and Responses-style
    reasoning summaries -- not the literal version, so gpt-4.1 stays out.
    Every new GPT generation must be added here.
    """
    return is_gpt5_model(model_name) or is_gpt6_model(model_name)


def _bare_model_id(model_name: str | None) -> str | None:
    """Normalize provider prefix ('openai/gpt-5.4') and klaude variant suffix (':xhigh')."""
    if not model_name:
        return None
    return model_name.lower().rsplit("/", 1)[-1].split(":", 1)[0]


def supports_extended_prompt_cache(model_name: str | None) -> bool:
    """Check if the OpenAI model supports prompt_cache_retention="24h".

    Source: https://developers.openai.com/api/docs/guides/prompt-caching
    Pricing is identical to in-memory, so we default to 24h for supported
    models to improve cache hit rates.
    """
    model_lower = _bare_model_id(model_name)
    if not model_lower:
        return False
    supported = {
        "gpt-5.5",
        "gpt-5.5-pro",
        "gpt-5.4",
        "gpt-5.2",
        "gpt-5.1-codex-max",
        "gpt-5.1",
        "gpt-5.1-codex",
        "gpt-5.1-codex-mini",
        "gpt-5.1-chat-latest",
        "gpt-5",
        "gpt-5-codex",
        "gpt-4.1",
    }
    return model_lower in supported


def supports_prompt_cache_options_ttl(model_name: str | None) -> bool:
    """Check if the OpenAI model supports prompt_cache_options.ttl."""
    model_lower = _bare_model_id(model_name)
    if not model_lower:
        return False
    # Official rule: GPT-5.6 and later take prompt_cache_options.ttl; older
    # generations take the legacy prompt_cache_retention instead.
    return model_lower in {
        "gpt-5.6",
        "gpt-5.6-sol",
        "gpt-5.6-terra",
        "gpt-5.6-luna",
        "gpt-6-astra",
        "gpt-6-sol",
        "gpt-6.1-sol",
        "gpt-6.1-terra",
        "gpt-6.2-astra",
        "gpt-6.2-sol",
        "gpt-6.3-astra",
        "gpt-6-luna",
    }


def build_prompt_cache_payload(
    model_id: str | None,
    cache_retention: str | None,
) -> dict[str, object]:
    """Build OpenAI prompt cache parameters for Responses-compatible requests."""
    if cache_retention in {"none", "short"}:
        return {}
    if supports_prompt_cache_options_ttl(model_id):
        return {"prompt_cache_options": {"ttl": "30m"}}
    if cache_retention == "long" or supports_extended_prompt_cache(model_id):
        return {"prompt_cache_retention": "24h"}
    return {}


def supports_image_detail_original(model_name: str | None) -> bool:
    """Check if the OpenAI model supports lossless `detail="original"` image inputs."""
    model_lower = _bare_model_id(model_name)
    if not model_lower:
        return False
    return model_lower.startswith(("gpt-5.4", "gpt-5.5", "gpt-5.6", "gpt-6"))


def resolve_openai_image_detail(model_name: str | None) -> str:
    """Choose the highest-fidelity OpenAI Responses image detail level for a model."""
    if supports_image_detail_original(model_name):
        return "original"
    if is_gpt5_plus_model(model_name):
        return "high"
    return "auto"


# -- Google --------------------------------------------------------------------


def is_gemini_model_any(model_name: str | None) -> bool:
    """Return True if the model name contains 'gemini' (any provider/format)."""
    return model_name is not None and "gemini" in model_name.lower()


def is_gemini3_model(model_name: str | None) -> bool:
    """Check if the model is any Gemini 3 variant."""
    if not model_name:
        return False
    return "gemini-3" in model_name.lower()


def supports_google_thinking(model_name: str | None) -> bool:
    """Check if the Google model supports thinking (Gemini 3+ or Gemini 2.5 Pro)."""
    if not model_name:
        return False
    return is_gemini3_plus_model(model_name) or "gemini-2.5-pro" in model_name


def is_gemini4_model(model_name: str | None) -> bool:
    """Check if the model is any Gemini 4 variant."""
    return model_name is not None and "gemini-4" in model_name.lower()


def supports_gemini_xhigh(model_name: str | None) -> bool:
    model_id = _bare_model_id(model_name)
    return model_id in {"gemini-4-neon", "gemini-4-hydrogen"}


def normalize_gemini4_effort(
    reasoning_effort: str | None,
    *,
    disabled: bool = False,
    model_id: str | None,
) -> str:
    """Normalize a reasoning effort value to what Gemini 4 accepts."""
    effort = "low" if disabled else (reasoning_effort or "medium")
    effort = {"minimal": "low", "none": "low", "max": "high"}.get(effort, effort)
    if effort == "xhigh" and not supports_gemini_xhigh(model_id):
        return "high"
    return effort


def is_gemini3_plus_model(model_name: str | None) -> bool:
    """Check for Gemini generations sharing level-based thinking and native tool images."""
    return is_gemini3_model(model_name) or is_gemini4_model(model_name)


# -- Zhipu (GLM) ---------------------------------------------------------------


def is_glm_model(model_name: str | None) -> bool:
    """Return True if the model is GLM-5 or GLM-4.7 (supports preserved thinking)."""
    if not model_name:
        return False
    model_lower = model_name.lower()
    return "glm-5" in model_lower or "glm-4.7" in model_lower


# -- xAI -----------------------------------------------------------------------


def is_xai_model(model_name: str | None) -> bool:
    """Return True if the model name represents an xAI model (OpenRouter prefix)."""
    return model_name is not None and model_name.startswith("x-ai/")


def is_grok_model(model_name: str | None) -> bool:
    """Return True if the model name contains 'grok' (any provider/format)."""
    return model_name is not None and "grok" in model_name.lower()
