from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from klaude_code.cli.main import app
from klaude_code.config import Config
from klaude_code.config.config import ModelConfig, ProviderConfig
from klaude_code.protocol.llm_param import LLMClientProtocol


@pytest.fixture
def model_config(monkeypatch: pytest.MonkeyPatch) -> Config:
    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="available",
                protocol=LLMClientProtocol.OPENAI,
                api_key="tinysecret",
                model_list=[
                    ModelConfig(model_name="live", model_id="upstream", effort="high"),
                    ModelConfig(model_name="disabled", model_id="off", disabled=True),
                ],
            ),
            ProviderConfig(
                provider_name="unavailable",
                protocol=LLMClientProtocol.OPENAI,
                model_list=[ModelConfig(model_name="keyless", model_id="keyless-upstream")],
            ),
        ],
        main_model="live",
        sub_agent_models={"finder": "live"},
        theme="dark",
    )
    monkeypatch.setattr("klaude_code.config.load_config", lambda: config)

    def unexpected_server() -> None:
        pytest.fail("model discovery must not start a server")

    return config


@pytest.mark.parametrize("show_all", [False, True])
def test_models_json_is_available_filtered_and_credential_free(model_config: Config, show_all: bool) -> None:
    del model_config
    args = ["models", "--json", *(["--all"] if show_all else [])]
    result = CliRunner().invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "tinysecret" not in result.output
    inventory = json.loads(result.output)
    assert inventory["defaults"]["main_model"] == "live"
    models = {entry["model_name"]: entry for entry in inventory["models"]}
    assert models["live"]["selector"] == "live@available"
    assert models["live"]["parameters"]["effort"] == "high"
    assert models["live"]["available"]
    if show_all:
        assert models["disabled"]["disabled"] and not models["disabled"]["available"]
        assert not models["keyless"]["disabled"] and not models["keyless"]["available"]
    else:
        assert set(models) == {"live"}


@pytest.mark.parametrize("show_all", [False, True])
def test_models_human_output_shows_roles_without_credentials(model_config: Config, show_all: bool) -> None:
    del model_config
    result = CliRunner().invoke(app, ["models", *(["--all"] if show_all else [])])
    assert result.exit_code == 0, result.output
    assert "live" in result.output and "main" in result.output and "finder" in result.output
    assert "live → upstream" in " ".join(result.output.split())
    assert "tinysecret" not in result.output
    assert ("disabled" in result.output) == show_all
    assert ("keyless" in result.output) == show_all


def test_models_human_output_shows_labels_and_copyable_selectors(model_config: Config) -> None:
    available, unavailable = model_config.provider_list
    available.provider_label = "Active Provider"
    available.model_list[0].model_label = "Active Model"
    available.model_list[1].model_label = "Paused Model"
    unavailable.provider_label = "Offline Provider"
    unavailable.model_list[0].model_label = "Offline Model"
    model_config.provider_list.append(
        ProviderConfig(
            provider_name="retired",
            provider_label="Retired Provider",
            protocol=LLMClientProtocol.OPENAI,
            disabled=True,
            model_list=[ModelConfig(model_name="old", model_label="Retired Model", model_id="old-upstream")],
        )
    )

    runner = CliRunner()
    result = runner.invoke(app, ["models", "--all"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert [line.split(" · ", 1)[0] for line in lines if line and not line.startswith(" ")] == [
        "Active Provider",
        "Offline Provider",
        "Retired Provider",
    ]
    for label, selector in (
        ("Active Model", "live@available"),
        ("Paused Model (disabled)", "disabled@available"),
        ("Offline Model", "keyless@unavailable"),
        ("Retired Model", "old@retired"),
    ):
        assert any(line.startswith(f"  {label}") for line in lines), result.output
        assert selector in result.output
    assert "→" not in result.output
    assert "upstream" not in result.output

    result = runner.invoke(app, ["models", "--json"])
    assert result.exit_code == 0, result.output
    (entry,) = json.loads(result.output)["models"]
    assert entry["model_name"] == "live"
    assert entry["provider"] == "available"
    assert entry["model_id"] == "upstream"
    assert entry["selector"] == "live@available"


@pytest.mark.parametrize(
    ("width", "model_name", "provider_name"),
    [
        (80, "deepseek-v4.1-flash", "openai-compatible-gateway"),
        (32, "gemini-4-hydrogen", "youtu-gemini"),
    ],
)
def test_models_human_output_keeps_long_selectors_on_one_line(
    model_config: Config, monkeypatch: pytest.MonkeyPatch, width: int, model_name: str, provider_name: str
) -> None:
    provider = model_config.provider_list[0]
    provider.provider_name = provider_name
    provider.model_list = [
        ModelConfig(model_name=model_name, model_label="Flash", effort="high"),
        ModelConfig(model_name="long-context", model_id="vendor/context-research-model"),
    ]
    monkeypatch.setenv("COLUMNS", str(width))

    result = CliRunner().invoke(app, ["models"])

    assert result.exit_code == 0, result.output
    assert f"    {model_name}@{provider_name}" in result.output.splitlines(), result.output


@pytest.mark.parametrize("show_all", [False, True])
def test_models_human_output_shows_provider_id_for_visible_unlabeled_models(
    model_config: Config, monkeypatch: pytest.MonkeyPatch, show_all: bool
) -> None:
    available, unavailable = model_config.provider_list
    available.provider_label = unavailable.provider_label = "Shared Provider"
    available.model_list[0].model_label = "Active Model"
    unavailable.api_key = "test-key"
    unavailable.model_list = [ModelConfig(model_name="live", model_id="second-upstream")]
    monkeypatch.setenv("COLUMNS", "80")

    result = CliRunner().invoke(app, ["models", *(["--all"] if show_all else [])])

    assert result.exit_code == 0, result.output
    assert "Shared Provider · unavailable · openai" in result.output
    assert "live → second-upstream" in " ".join(result.output.split())
    first_heading = "Shared Provider · available · openai" if show_all else "Shared Provider · openai"
    lines = result.output.splitlines()
    assert lines[0] == first_heading
    assert lines[1].startswith("  Active Model") and lines[1].endswith("live@available")


def test_models_with_no_available_models_explains_all_flag(model_config: Config) -> None:
    model_config.provider_list[0].disabled = True
    result = CliRunner().invoke(app, ["models"])
    assert result.exit_code == 0
    assert "no models available" in result.output
    assert "klaude models --all" in result.output


def test_models_human_output_shows_supported_efforts_speeds_and_omits_noise(monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.protocol.llm_param import ModelSpeedOverride, OpenRouterProviderRouting, Thinking

    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="openai",
                protocol=LLMClientProtocol.RESPONSES,
                api_key="test-key",
                model_list=[
                    ModelConfig(
                        model_name="gpt-6.2-astra",
                        model_id="gpt-6.2-astra",
                        verbosity="low",
                        supported_efforts=["low", "medium", "high", "xhigh", "max"],
                        thinking=Thinking(reasoning_effort="medium", reasoning_summary="concise"),
                        speeds={"fast": ModelSpeedOverride(fast_mode=True)},
                        provider_routing=OpenRouterProviderRouting(sort="throughput"),
                    ),
                    ModelConfig(
                        model_name="gpt-6.2-sol-pro",
                        model_id="gpt-6.2-sol",
                        verbosity="low",
                        thinking=Thinking(reasoning_effort="max", reasoning_mode="pro", reasoning_summary="concise"),
                    ),
                    ModelConfig(
                        model_name="gpt-6-luna",
                        model_id="gpt-6-luna",
                        verbosity="low",
                        thinking=Thinking(reasoning_effort="low", reasoning_summary="concise"),
                    ),
                ],
            ),
            ProviderConfig(
                provider_name="google",
                protocol=LLMClientProtocol.GOOGLE,
                model_list=[
                    ModelConfig(
                        model_name="gemini-4-neon",
                        model_id="gemini-4-neon",
                        supported_efforts=["low", "medium", "high", "xhigh"],
                        thinking=Thinking(reasoning_effort="medium"),
                    ),
                ],
            ),
        ],
        main_model="gpt-6.2-astra",
        theme="dark",
    )
    monkeypatch.setattr("klaude_code.config.load_config", lambda: config)

    result = CliRunner().invoke(app, ["models", "--all"])
    assert result.exit_code == 0, result.output
    normalized = " ".join(result.output.split())
    assert "effort low/medium/high/xhigh/max" in normalized
    assert "speed fast" in normalized
    assert "pro max" in normalized
    assert "gemini-4-neon effort low/medium/high/xhigh" in normalized
    for noise in ("summary", "concise", "verbosity", "provider routing", "adaptive thinking"):
        assert noise not in normalized


def test_models_display_indents_wrapped_lines_at_inline_and_narrow_widths() -> None:
    from io import StringIO

    from rich.console import Console

    from klaude_code.cli.list_model import display_models_and_providers
    from klaude_code.protocol.llm_param import ModelSpeedOverride, Thinking

    config = Config(
        provider_list=[
            ProviderConfig(
                provider_name="chatgpt",
                protocol=LLMClientProtocol.RESPONSES,
                api_key="test-key",
                model_list=[
                    ModelConfig(
                        model_name="gpt-6.2-sol",
                        model_id="gpt-6.2-sol",
                        supported_efforts=["low", "medium", "high", "xhigh", "max"],
                        thinking=Thinking(reasoning_effort="medium"),
                        speeds={"fast": ModelSpeedOverride(fast_mode=True)},
                    ),
                    ModelConfig(
                        model_name="gpt-6.2-sol-pro",
                        model_id="gpt-6.2-sol",
                        thinking=Thinking(reasoning_effort="max", reasoning_mode="pro"),
                    ),
                ],
            )
        ],
        main_model="gpt-6.2-sol",
        sub_agent_models={
            "finder": "gpt-6.2-sol",
            "code-reviewer": "gpt-6.2-sol",
            "code-maintenance-reviewer": "gpt-6.2-sol",
        },
        theme="dark",
    )

    # Medium width (80 cols): side-by-side with aligned hanging indent, never col-0 wrapped.
    buf_inline = StringIO()
    display_models_and_providers(
        config,
        show_credentials=False,
        console=Console(file=buf_inline, width=80, force_terminal=False, color_system=None),
    )
    inline_lines = [line for line in buf_inline.getvalue().splitlines() if line.strip()]
    # Every model/continuation line starts with spaces (only the provider header starts at col 0).
    assert inline_lines[0].startswith("chatgpt")
    for line in inline_lines[1:]:
        assert line.startswith("  "), repr(line)
    # Continuation lines align with the annotation column ("main ...").
    first_sol = next(line for line in inline_lines if "gpt-6.2-sol" in line and "pro" not in line)
    effort_line = next(line for line in inline_lines if "effort low/medium/high/xhigh/max" in line)
    assert first_sol.index("main") == effort_line.index("effort")

    # Narrow width (56 cols): stacked with 4-space nested indent under the 2-space model line.
    buf_narrow = StringIO()
    display_models_and_providers(
        config,
        show_credentials=False,
        console=Console(file=buf_narrow, width=56, force_terminal=False, color_system=None),
    )
    narrow_lines = [line for line in buf_narrow.getvalue().splitlines() if line.strip()]
    effort_narrow = next(line for line in narrow_lines if "effort low/medium/high/xhigh/max" in line)
    assert effort_narrow.startswith("    effort "), repr(effort_narrow)


def test_builtin_claude5_efforts_complete_and_fast_models_locked() -> None:
    from klaude_code.config.builtin_config import get_builtin_config

    builtin = get_builtin_config()
    by_provider = {p.provider_name: {m.model_name: m for m in p.model_list} for p in builtin.provider_list}

    for provider_name in ("anthropic", "aws-bedrock", "openrouter", "youtu-anthropic"):
        for model_name in ("fable", "sonnet", "opus"):
            assert by_provider[provider_name][model_name].supported_efforts == [
                "low",
                "medium",
                "high",
                "xhigh",
                "max",
            ], f"{model_name}@{provider_name}"

    assert by_provider["anthropic"]["haiku"].supported_efforts == []
    assert by_provider["openai"]["gpt-6-luna"].supported_efforts == []
    assert by_provider["google"]["gemini-flash-lite"].supported_efforts == []
