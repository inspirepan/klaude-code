"""Tests for orthogonal effort & speed model config, selector resolution, and runtime switching."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest

from klaude_code.agent.runtime.config_ops import ModelSwitcher
from klaude_code.agent.runtime.llm import FallbackLLMClient, create_llm_client_for_candidates
from klaude_code.config.builtin_config import get_builtin_config
from klaude_code.config.config import Config, ModelConfig, ProviderConfig
from klaude_code.protocol import llm_param
from klaude_code.session.session import Session


def test_clamp_effort_matches_pi_policy() -> None:
    supported = ["low", "medium", "high", "max"]
    assert llm_param.clamp_effort(supported, "high") == "high"
    # Unsupported xhigh clamps upward first to max.
    assert llm_param.clamp_effort(supported, "xhigh") == "max"
    # Unsupported minimal clamps upward to low.
    assert llm_param.clamp_effort(supported, "minimal") == "low"
    # Unsupported max on xhigh-capped model clamps downward to xhigh.
    assert llm_param.clamp_effort(["low", "medium", "high", "xhigh"], "max") == "xhigh"
    assert llm_param.clamp_effort([], "high") is None


def test_next_effort_cycles_and_handles_single_or_empty() -> None:
    assert llm_param.next_effort([], "high") is None
    assert llm_param.next_effort(["high"], "high") is None
    assert llm_param.next_effort(["low", "medium", "high"], "low") == "medium"
    assert llm_param.next_effort(["low", "medium", "high"], "high") == "low"
    assert llm_param.next_effort(["low", "medium", "high"], "xhigh") == "low"


def test_selector_supports_orthogonal_effort_and_speed_combinations(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic")
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek")
    monkeypatch.setenv("MOONSHOT_API_KEY", "test-moonshot")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter")

    config = get_builtin_config()

    # Anthropic opus: arbitrary effort + fast combination
    opus_max_fast = config.get_model_config("opus:max:fast@anthropic")
    assert opus_max_fast.effort == "max"
    assert opus_max_fast.fast_mode is True
    assert opus_max_fast.effective_speed == "fast"
    assert opus_max_fast.cost == llm_param.Cost(input=8, output=40, cache_read=0.4, cache_write=10)
    # Modifier order is flexible
    assert config.get_model_config("opus:fast:max@anthropic") == opus_max_fast

    # OpenAI Astra: high + fast uses priority processing at twice the standard price.
    astra_high_fast = config.get_model_config("gpt-6.3-astra:high:fast@openai")
    assert astra_high_fast.model_id == "gpt-6.3-astra"
    assert config.get_model_config("astra:high:fast@openai") == astra_high_fast
    assert astra_high_fast.effective_effort == "high"
    assert astra_high_fast.service_tier == "priority"
    assert astra_high_fast.fast_mode is True
    assert astra_high_fast.cost == llm_param.Cost(input=16, output=80, cache_read=0.8, cache_write=20)

    router_astra = config.get_model_config("gpt-6:max:fast@openrouter")
    assert router_astra.model_id == "openai/gpt-6.3-astra"
    assert router_astra.effective_effort == "max"
    assert router_astra.provider_routing == llm_param.OpenRouterProviderRouting(only=["openai/fast"])
    assert not config.iter_model_config_candidates("gpt-6.2-astra")

    # GPT-5.5 clamps :max down to xhigh
    gpt55_max = config.get_model_config("gpt-5.5:max@openai")
    assert gpt55_max.effective_effort == "xhigh"
    assert config.resolve_model_location("gpt-5.5:max@openai") == ("gpt-5.5:xhigh", "openai")

    # Standalone reasoning_mode=pro model + legacy alias compatibility
    pro_cfg = config.get_model_config("gpt-6.2-sol-pro@openai")
    assert pro_cfg.thinking is not None
    assert pro_cfg.thinking.reasoning_mode == "pro"
    assert pro_cfg.thinking.reasoning_effort == "max"
    assert config.get_model_config("gpt-6.2-sol:pro:max@openai") == pro_cfg

    # DeepSeek off / high / max on Anthropic protocol
    ds_off = config.get_model_config("deepseek-flash@deepseek")
    assert ds_off.effective_effort == "off"
    assert ds_off.thinking is not None and ds_off.thinking.type == "disabled"
    ds_max = config.get_model_config("deepseek-flash:max@deepseek")
    assert ds_max.effective_effort == "max"
    assert ds_max.effort == "max"
    assert ds_max.thinking is not None and ds_max.thinking.type == "enabled"

    # Moonshot kimi:fast swaps model_id and doubles cost without setting fast_mode
    kimi_fast = config.get_model_config("kimi:low:fast@moonshot-cn")
    assert kimi_fast.model_id == "kimi-k3.1-pro-highspeed"
    assert kimi_fast.effort == "low"
    assert kimi_fast.effective_speed == "fast"
    assert kimi_fast.cost is not None and kimi_fast.cost.input == 26

    # Reject unknown speed on models that do not define it
    with pytest.raises(ValueError, match="Unknown model"):
        config.get_model_config("sonnet:fast@anthropic")


def test_parse_model_selector_modifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    config = get_builtin_config()

    assert config.parse_model_selector_modifiers("gpt-6.3-astra:xhigh:fast@openai") == (
        "gpt-6.3-astra@openai",
        "xhigh",
        "fast",
    )
    assert config.parse_model_selector_modifiers("gpt-6.3-astra@openai") == (
        "gpt-6.3-astra@openai",
        "medium",
        None,
    )


def test_fallback_client_apply_effort_updates_candidates_persists_meta_and_keeps_fixed_fallback(
    tmp_path: Path,
) -> None:
    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="p1",
                protocol=llm_param.LLMClientProtocol.RESPONSES,
                api_key="k1",
                model_list=[
                    ModelConfig(
                        model_name="gpt-6.2-astra",
                        model_id="gpt-6.2-astra",
                        supported_efforts=["low", "medium", "high", "xhigh", "max"],
                        thinking=llm_param.Thinking(reasoning_effort="medium", reasoning_summary="concise"),
                        speeds={"fast": llm_param.ModelSpeedOverride(fast_mode=True, service_tier="priority")},
                    ),
                    ModelConfig(
                        model_name="gpt-6.2-sol-pro",
                        model_id="gpt-6.2-sol",
                        supported_efforts=[],
                        thinking=llm_param.Thinking(
                            reasoning_effort="max",
                            reasoning_mode="pro",
                            reasoning_summary="concise",
                        ),
                    ),
                ],
            ),
            ProviderConfig(
                provider_name="p2",
                protocol=llm_param.LLMClientProtocol.RESPONSES,
                api_key="k2",
                model_list=[
                    ModelConfig(
                        model_name="gpt-6.2-astra",
                        model_id="gpt-6.2-astra",
                        supported_efforts=["low", "medium", "high"],
                        thinking=llm_param.Thinking(reasoning_effort="medium", reasoning_summary="concise"),
                        speeds={"fast": llm_param.ModelSpeedOverride(fast_mode=True, service_tier="priority")},
                    )
                ],
            ),
        ]
    )
    candidates = config.iter_model_config_candidates(["gpt-6.2-astra:fast", "gpt-6.2-sol-pro@p1"])
    client = create_llm_client_for_candidates(candidates)
    assert isinstance(client, FallbackLLMClient)

    session = Session.create(work_dir=tmp_path)
    session.model_config_name = "gpt-6.2-astra:fast"
    session.ensure_meta_exists()

    class _FakeAgent:
        def __init__(self) -> None:
            self.session = session
            self.profile: Any = type("_Profile", (), {"llm_client": client})()

    agent = _FakeAgent()
    switcher = ModelSwitcher(model_profile_provider=cast(Any, object()))
    prev, curr, updated_cfg = switcher.change_effort(cast(Any, agent), effort="xhigh")

    assert prev == "medium"
    assert curr == "xhigh"
    assert updated_cfg.effective_effort == "xhigh"
    assert updated_cfg.effective_speed == "fast"
    assert session.model_effort == "xhigh"
    # Keep session.model_config_name untouched so fallback chains survive resume and /new stays clean.
    assert session.model_config_name == "gpt-6.2-astra:fast"
    # Effort is immediately persisted to session metadata even when idle.
    loaded_meta = Session.load_meta(session.id, work_dir=tmp_path)
    assert loaded_meta.model_effort == "xhigh"
    assert loaded_meta.model_config_name == "gpt-6.2-astra:fast"
    # Second fallback candidate clamps xhigh -> high while preserving :fast.
    assert client.candidates[1].llm_config.effective_effort == "high"
    assert client.candidates[1].selector == "gpt-6.2-astra:high:fast@p2"
    # Fixed-effort fallback candidate (gpt-6.2-sol-pro) is not mutated.
    assert client.candidates[2].llm_config.effective_effort == "max"
    assert client.candidates[2].selector == "gpt-6.2-sol-pro@p1"
    # Default config is untouched.
    assert config.main_model is None


def test_openai_responses_off_effort_sends_reasoning_none() -> None:
    cfg = llm_param.LLMConfigParameter(
        provider_name="openai",
        protocol=llm_param.LLMClientProtocol.RESPONSES,
        model_id="custom-gpt",
        supported_efforts=["off", "medium", "high"],
        thinking=llm_param.Thinking(reasoning_effort="medium", reasoning_summary="concise"),
    )
    updated = llm_param.apply_effort_to_config(cfg, "off")
    assert updated.thinking is not None
    assert updated.thinking.reasoning_effort == "none"
    assert updated.effective_effort == "off"


def test_split_search_query_modifiers_extracts_base_query_and_modifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-openai")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic")
    config = get_builtin_config()

    assert config.split_search_query_modifiers("gpt-6.2-sol:high:fast@openai") == (
        "gpt-6.2-sol@openai",
        "high",
        "fast",
    )
    assert config.split_search_query_modifiers("opus:max") == ("opus", "max", None)
    assert config.split_search_query_modifiers("sonnet") == ("sonnet", None, None)
