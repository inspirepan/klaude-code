import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from klaude_code.cli import cost_cmd
from klaude_code.cli.main import app
from klaude_code.config import Config
from klaude_code.config import loader as config_loader
from klaude_code.config.config import ModelConfig, ProviderConfig
from klaude_code.protocol.llm_param import LLMClientProtocol
from klaude_code.protocol.models import TaskMetadata, TaskMetadataItem, Usage
from klaude_code.session.codec import encode_jsonl_line


def test_cost_cache_version_includes_cache_write_tokens_schema() -> None:
    assert cost_cmd.COST_CACHE_VERSION >= 4


def test_usage_normalized_and_net_input_tokens_reconcile_for_legacy_bedrock() -> None:
    legacy = Usage(input_tokens=20, cached_tokens=100, cache_write_tokens=0)
    assert legacy.net_input_tokens == 20
    assert legacy.normalized_input_tokens == 120
    assert legacy.net_input_tokens + legacy.cached_tokens + legacy.cache_write_tokens == legacy.normalized_input_tokens

    inclusive = Usage(input_tokens=400, cached_tokens=100, cache_write_tokens=50)
    assert inclusive.net_input_tokens == 250
    assert inclusive.normalized_input_tokens == 400
    assert (
        inclusive.net_input_tokens + inclusive.cached_tokens + inclusive.cache_write_tokens
        == inclusive.normalized_input_tokens
    )


def test_cost_resolves_labels_without_changing_cached_model_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first = ModelConfig(model_id="upstream-v1", model_label="Shared Label")
    second = ModelConfig(model_id="upstream-v2", model_label="Shared Label")
    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="openrouter",
                protocol=LLMClientProtocol.OPENROUTER,
                model_list=[first, second, ModelConfig(model_id="collision-id", model_label="Router Label")],
            ),
            ProviderConfig(
                provider_name="openrouter/OpenAI",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[ModelConfig(model_id="collision-id", model_label="Custom Label")],
            ),
            ProviderConfig(
                provider_name="gateway",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[ModelConfig(model_id="gateway-id", model_label="Gateway Label")],
            ),
            ProviderConfig(
                provider_name="gateway/subteam",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[ModelConfig(model_id="upstream-v1", model_label="Subteam Label")],
            ),
            ProviderConfig(
                provider_name="direct",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[ModelConfig(model_id="upstream-v1", model_label="Direct Label")],
            ),
        ],
    )
    monkeypatch.setattr(config_loader, "load_config", lambda: config)
    events = tmp_path / "events.jsonl"
    cache = tmp_path / "cost_cache.json"
    rows = [
        ("upstream-v1", "openrouter/Vendor", 100),
        ("upstream-v2", "openrouter/Vendor", 200),
        ("collision-id", "openrouter/OpenAI", 300),
        ("upstream-v1", "gateway/subteam", 400),
        ("gateway-id", "gateway/external", 500),
        ("unknown", "direct", 600),
    ]
    events.write_text(
        "\n".join(
            encode_jsonl_line(
                TaskMetadataItem(
                    main_agent=TaskMetadata(model_name=model, provider=provider, usage=Usage(input_tokens=tokens)),
                )
            )
            for model, provider, tokens in rows
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(cost_cmd, "COST_CACHE_PATH", cache)
    monkeypatch.setattr(cost_cmd, "iter_all_sessions", lambda: iter([("session", events)]))

    runner = CliRunner()
    result = runner.invoke(app, ["cost", "--all"], env={"COLUMNS": "120"})
    assert result.exit_code == 0, result.output
    assert result.output.count("Shared Label") == 4  # Two models, daily and total.
    assert result.output.count("Subteam Label") == 2
    assert result.output.count("unknown") == 2
    assert result.output.count("collision-id") == 2
    assert result.output.count("gateway-id") == 2
    assert all(provider in result.output for provider in ("openrouter", "gateway"))
    assert all(
        provider not in result.output for provider in ("openrouter/OpenAI", "gateway/subteam", "gateway/external")
    )
    assert all(
        label not in result.output for label in ("Router Label", "Custom Label", "Gateway Label", "Direct Label")
    )
    cached = cache.read_text(encoding="utf-8")
    entries = json.loads(cached)["sessions"][str(events)]["entries"]
    assert [(entry["model_name"], entry["provider"], entry["input_tokens"]) for entry in entries] == rows

    def unexpected_rescan(_events: Path) -> list[dict[str, Any]]:
        pytest.fail("cost must reuse cached stats after a label change")

    monkeypatch.setattr(cost_cmd, "_aggregate_session_entries", unexpected_rescan)
    first.model_label = "Renamed [v1]"
    renamed = runner.invoke(app, ["cost", "--all"], env={"COLUMNS": "120"})
    assert renamed.exit_code == 0, renamed.output
    assert renamed.output.count("Renamed [v1]") == 2
    assert renamed.output.replace("Renamed [v1]", "Shared Label") == result.output
    assert cache.read_text(encoding="utf-8") == cached
