import pytest

from klaude_code.config.builtin_config import get_builtin_config
from klaude_code.protocol import llm_param


@pytest.mark.parametrize(
    ("element", "cost"),
    [
        ("argon", llm_param.Cost(input=4, output=20, cache_read=0.2)),
        ("carbon", llm_param.Cost(input=4, output=20, cache_read=0.2)),
        ("neon", llm_param.Cost(input=3, output=15, cache_read=0.15)),
        ("hydrogen", llm_param.Cost(input=1.5, output=7.5, cache_read=0.075)),
    ],
)
def test_gemini4_model_resolves_across_providers(element: str, cost: llm_param.Cost) -> None:
    config = get_builtin_config()
    expected_providers = ["google", "google-vertex", "openrouter"]
    config.provider_list = [p for p in config.provider_list if p.provider_name in expected_providers]
    for provider in config.provider_list:
        provider.disabled = False
        provider.api_key = "test-key"
        provider.google_application_credentials = "fake.json"
        provider.google_cloud_project = "test-project"
        provider.google_cloud_location = "global"

    tiers = [("", "medium"), (":low", "low"), (":high", "high")]
    if element in {"neon", "hydrogen"}:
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

    for provider_name in expected_providers:
        prefix = "google/" if provider_name == "openrouter" else ""
        assert config.get_model_config(f"gemini-flash@{provider_name}").model_id == f"{prefix}gemini-3.8-flash"
        assert config.get_model_config(f"gemini-pro@{provider_name}").model_id == f"{prefix}gemini-3.1-pro-preview"
