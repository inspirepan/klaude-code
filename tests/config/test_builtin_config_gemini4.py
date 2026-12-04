import pytest

from klaude_code.config.builtin_config import get_builtin_config
from klaude_code.protocol import llm_param


@pytest.mark.parametrize(
    ("element", "cost"),
    [
        ("carbon", llm_param.Cost(input=4, output=20, cache_read=0.2)),
        ("neon", llm_param.Cost(input=3, output=15, cache_read=0.15)),
        ("hydrogen", llm_param.Cost(input=1.5, output=7.5, cache_read=0.075)),
    ],
)
def test_gemini4_model_resolves_across_providers(
    monkeypatch: pytest.MonkeyPatch, element: str, cost: llm_param.Cost
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setenv("YOUTU_API_KEY", "test-youtu-key")
    config = get_builtin_config()

    expected_providers = ["google", "openrouter"]
    tiers = [("", "medium"), (":low", "low"), (":high", "high")]
    if element in {"neon", "hydrogen"}:
        expected_providers.append("youtu-gemini")
        tiers.append((":xhigh", "xhigh"))

    for suffix, effort in tiers:
        model_name = f"gemini-4-{element}{suffix}"
        candidates = config.iter_model_config_candidates(model_name)
        assert [candidate.provider for candidate in candidates] == expected_providers
        for provider_name in expected_providers:
            resolved = config.get_model_config(f"{model_name}@{provider_name}")
            assert config.get_model_config(f"{element}{suffix}@{provider_name}") == resolved
            prefix = "google/" if provider_name == "openrouter" else ""
            assert resolved.model_id == f"{prefix}gemini-4-{element}"
            assert resolved.context_limit == 1048576
            assert resolved.max_tokens == 65536
            assert resolved.supports_vision
            assert resolved.thinking is not None
            assert resolved.thinking.reasoning_effort == effort
            assert resolved.thinking.budget_tokens is None
            assert resolved.cost == cost
            if provider_name == "youtu-gemini":
                assert resolved.protocol is llm_param.LLMClientProtocol.GOOGLE
                assert resolved.base_url == "https://api.youtu.uk/gemini"
                assert resolved.api_key == "test-youtu-key"

    for provider_name in ("google", "openrouter"):
        prefix = "google/" if provider_name == "openrouter" else ""
        assert (
            config.get_model_config(f"gemini-flash-lite@{provider_name}").model_id == f"{prefix}gemini-3.5-flash-lite"
        )


def test_builtin_config_pruned_providers_and_models() -> None:
    config = get_builtin_config()
    by_provider = {p.provider_name: [m.model_name for m in p.model_list] for p in config.provider_list}

    for removed_provider in ("azure-openai-responses", "google-vertex", "minimax", "xai-grok-build"):
        assert removed_provider not in by_provider

    assert by_provider["chatgpt"] == [
        "gpt-6.2-astra",
        "gpt-6.2-astra:fast",
        "gpt-6.2-astra:high",
        "gpt-6.2-astra:xhigh",
        "gpt-6.2-astra:max",
        "gpt-6.2-sol",
        "gpt-6.2-sol:fast",
        "gpt-6.2-sol:high",
        "gpt-6.2-sol:xhigh",
        "gpt-6.2-sol:max",
        "gpt-6.2-sol:pro:max",
        "gpt-6.1-terra",
        "gpt-6.1-terra:fast",
        "gpt-6.1-terra:high",
        "gpt-6.1-terra:xhigh",
        "gpt-6.1-terra:max",
        "gpt-6-luna",
    ]
    assert by_provider["google"] == [
        "gemini-4-carbon",
        "gemini-4-carbon:low",
        "gemini-4-carbon:high",
        "gemini-4-neon",
        "gemini-4-neon:low",
        "gemini-4-neon:high",
        "gemini-4-neon:xhigh",
        "gemini-4-hydrogen",
        "gemini-4-hydrogen:low",
        "gemini-4-hydrogen:high",
        "gemini-4-hydrogen:xhigh",
        "gemini-flash-lite",
    ]
    assert by_provider["opencode-go"] == [
        "deepseek-flash",
        "deepseek-flash:high",
        "deepseek-flash:max",
    ]
    openrouter_models = set(by_provider["openrouter"])
    for removed in (
        "gemini-4-argon",
        "gemini-4-argon:low",
        "gemini-4-argon:high",
        "gemini-pro",
        "gemini-flash",
        "gemini-flash:low",
        "minimax",
        "glm",
        "glm-flash",
        "kimi",
        "kimi:low",
        "kimi:high",
    ):
        assert removed not in openrouter_models
    assert "gemini-flash-lite" in openrouter_models
    assert {"gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen"}.issubset(openrouter_models)
