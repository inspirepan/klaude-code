"""Run offline with `uv run --no-sync --offline python tests/blood/config/check.py`."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import tempfile
import termios
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable

    from pydantic import BaseModel

    from klaude_code.config import Config

ROOT = Path(__file__).resolve().parents[3]
SECRET = "fixture-must-stay-private"


def build(stage: Path) -> Path:
    binary = stage / "config-test"
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", Path(__file__).with_name("driver.blood"), binary, "config"],
        check=True,
        timeout=180,
    )
    return binary


def run(binary: Path, *args: str, data: str = "", status: int = 0) -> str:
    result = subprocess.run([binary, *args], capture_output=True, input=data, text=True, check=False, timeout=45)
    assert SECRET not in result.stdout + result.stderr, f"credential leaked by {args[0]}"
    assert result.returncode == status, (args, result.returncode, result.stderr)
    return result.stdout if status == 0 else result.stderr


def inventory(binary: Path, config: Config, *, compare_text: bool = True) -> None:
    from rich.console import Console

    from klaude_code.cli.models_cmd import build_json_inventory, display_models_and_providers

    for all_models in (False, True):
        flags = ("--all",) if all_models else ()
        expected = build_json_inventory(config, show_all=all_models)
        actual = json.loads(run(binary, "models", "--json", *flags))
        assert actual == expected, "JSON inventory differs from Python"
        if not compare_text or not expected["models"]:
            continue
        for width in (56, 80, 120):
            buffer = StringIO()
            console = Console(file=buffer, width=width, force_terminal=False, color_system=None)
            display_models_and_providers(config, show_all=all_models, console=console)
            os.environ["COLUMNS"] = str(width)
            rendered = run(binary, "models", *flags)
            if rendered != buffer.getvalue():
                from difflib import unified_diff

                diff = unified_diff(buffer.getvalue().splitlines(True), rendered.splitlines(True), "python", "blood")
                raise AssertionError("".join(diff)[:1500])


def terminal(binary: Path, config: Config) -> None:
    from rich.console import Console

    from klaude_code.cli.models_cmd import display_models_and_providers

    env = {key: value for key, value in os.environ.items() if key != "COLUMNS"}
    env.update(TERM="xterm-256color")
    for width, settings, marker in (
        (56, {}, "\x1b[1;38;5;73m"),
        (80, {"COLORTERM": "truecolor", "COLORFGBG": "0;15"}, "\x1b[1;38;2;42;144;144m"),
        (120, {"NO_COLOR": "1"}, ""),
    ):
        master, slave = os.openpty()
        with os.fdopen(master, "rb", buffering=0) as reader, os.fdopen(slave, "wb") as writer:
            termios.tcsetwinsize(slave, (40, width))
            with subprocess.Popen(
                [binary, "models"], stdin=subprocess.DEVNULL, stdout=writer, stderr=subprocess.PIPE, env=env | settings
            ) as child:
                writer.close()
                output = bytearray()
                while True:
                    try:
                        chunk = reader.read(4096)
                    except OSError as exc:
                        if exc.errno != 5:  # Linux PTY EOF
                            raise
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                assert child.wait(timeout=15) == 0
        rendered = output.decode().replace("\r\n", "\n")
        assert SECRET not in rendered
        assert (marker in rendered) if marker else ("\x1b" not in rendered)
        buffer = StringIO()
        console = Console(file=buffer, width=width, force_terminal=False, color_system=None)
        display_models_and_providers(config, show_all=False, console=console)
        assert re.sub(r"\x1b\[[0-9;]*m", "", rendered) == buffer.getvalue(), f"PTY width {width}"


def candidates(binary: Path, config: Config) -> int:
    from klaude_code.protocol.llm_param import EFFORT_LEVELS

    cases: list[str | list[str]] = [
        ["obsolete", "opus@anthropic", "opus", "sonnet", "opus55"],
        ["missing@", "@bad", "gpt-6", "astra", "gpt-6-luna"],
        "gpt-6.2-astra",
        "unknown",
        "opus:max:bogus",
        "sonnet:fast@anthropic",
    ]
    for p in config.provider_list:
        for m in p.model_list:
            name = m.model_name
            provider = p.provider_name.upper()
            cases.extend((name, f"{name}@{provider}", f"  {name} @ {provider} "))
            cases.extend(f"{alias}@{provider}" for alias in m.model_alias)
            cases.extend(f"{name}:{effort}@{provider}" for effort in EFFORT_LEVELS)
            for speed in m.speeds:
                cases.append(f"{name}:{speed}@{provider}")
                cases.extend(f"{name}:{level}:{speed}@{provider}" for level in m.supported_efforts)
                cases.extend(f"{name}:{speed}:{level}@{provider}" for level in m.supported_efforts)
    lines = run(binary, "candidates", data=json.dumps(cases)).splitlines()
    for pref, line in zip(cases, lines, strict=True):
        expected: list[dict[str, Any]] = []
        for candidate in config.iter_model_config_candidates(pref):
            row = candidate.llm_config.model_dump(
                mode="json",
                exclude_none=True,
                exclude={
                    "provider_name",
                    "api_key",
                    "base_url",
                    "aws_access_key",
                    "aws_secret_key",
                    "aws_profile",
                    "aws_session_token",
                    "aws_region",
                },
            )
            for key in (
                "selector",
                "provider",
                "model_name",
                "base_model_name",
                "default_effort",
                "model_label",
                "provider_label",
            ):
                if (value := getattr(candidate, key)) is not None:
                    row[key] = value
            expected.append(row)
        actual = json.loads(line)
        assert actual == expected, (pref, actual, expected)
    return len(cases)


def discovery(binary: Path, config: Config) -> int:
    from klaude_code.config import build_model_catalog_entry
    from klaude_code.config.config import format_model_id_for_display
    from klaude_code.config.model_matcher import match_model_from_config
    from klaude_code.protocol.llm_param import next_effort
    from klaude_code.tui.terminal.model_selector import ModelPickerState, build_model_option_infos

    entries = config.iter_model_entries(only_available=True, include_disabled=False)
    catalog = [build_model_catalog_entry(entry) for entry in entries]
    rows = [entry.model_dump(mode="json") for entry in catalog]
    actual = json.loads(run(binary, "catalog"))
    assert actual == {"models": rows, "revision": 1, "model_efforts": config.model_efforts}
    picker = ModelPickerState(build_model_option_infos(catalog), model_efforts=config.model_efforts)
    for entry, line in zip(entries, run(binary, "picker").splitlines(), strict=True):
        effort = picker.active_effort(entry.selector)
        label = format_model_id_for_display(config, entry.model_id or "", provider=entry.provider)
        expected_row = [entry.selector, effort, next_effort(entry.supported_efforts, effort), label]
        assert json.loads(line) == expected_row, (line, expected_row)
    queries = [
        "",
        "  ",
        "astra",
        "ASTRA@OpenAi",
        " gpt-6@OPENAI ",
        "gpt 6 3 astra",
        "gpt-6.2-sol:pro:max",
        "gpt-6:medium:fast@openai",
        "gpt-6:fast:high",
        "gpt-5.5:max",
        "GPT-6.1-TERRA@OPENROUTER",
        "gpt-6.2-astra@openai",
        "gpt@open",
        "gpt63",
        "gpt-6.3",
        "claude",
        "claude-fab",
        "claude fable",
        "opus@anth",
        "opus:max@Anthropic",
        "sonnet:fast",
        "kimi:fast:low",
        "shared@missing",
        "deEpSeeK",
        "@ambiguous",
        "invalid@",
        "hidden@custom",
        "gemini",
        "gemini4carbon",
        "gpt-6.2-sol:pr",
        "dsf",
        "local",
        "local:fast",
        "customalias",
        "OPENAI",
        "not-a-selector",
        "  opUs5-5  ",
    ]
    for entry in entries:
        name = entry.model_name
        queries.extend([name, name.upper(), entry.selector, f"{name[:-1]}@{entry.provider}", f"{name}:max"])
        queries.extend(entry.model_alias)
        queries.extend(f"{alias.upper()}@{entry.provider}" for alias in entry.model_alias)
        if entry.model_id:
            queries.append(entry.model_id)
    queries = list(dict.fromkeys(queries))
    lines = run(binary, "discovery", *queries).splitlines()
    for text, line in zip(queries, lines, strict=True):
        match = match_model_from_config(text)
        diagnosis = config.diagnose_model(text)
        query, effort, speed = config.split_search_query_modifiers(text)
        resolved = config.parse_model_selector_modifiers(text)
        expected = {
            "matched_model": match.matched_model,
            "filtered_models": [row.selector for row in match.filtered_models],
            "filter_hint": match.filter_hint,
            "error_message": match.error_message,
            "diagnosis": {
                "availability": diagnosis.availability.value,
                "detail": diagnosis.detail,
                "suggestions": diagnosis.suggestions,
            },
            "display": config.format_model_selector_for_display(text),
            "modifiers": {"query": query, "effort": effort, "speed": speed},
            "resolved": list(resolved) if resolved else None,
        }
        result = json.loads(line)
        for key, value in expected.items():
            assert result[key] == value, (text, key, result[key], value)
    return len(queries)


def roles(binary: Path, config: Config) -> None:
    from klaude_code.agent.runtime.llm import FallbackLLMClient, build_llm_clients, collect_model_config_warnings

    result = json.loads(run(binary, "roles"))
    warnings = collect_model_config_warnings(config)
    assert result["warnings"] == warnings, (result["warnings"], warnings)
    try:
        clients = build_llm_clients(config)
    except ValueError:
        return
    for key, client in (
        ("main", clients.main),
        ("fast", clients.get_fast_client()),
        ("compact", clients.get_compact_client()),
    ):
        assert isinstance(client, FallbackLLMClient)
        expected = [candidate.selector for candidate in client.candidates]
        assert result[key] == expected, (key, result[key], expected)


def validation(binary: Path) -> int:
    import yaml

    from klaude_code.config.builtin_config import SAFE_YAML_LOADER
    from klaude_code.config.config import (
        ModelConfig,
        UserConfig,
        UserProviderConfig,
        WebSearchConfig,
        WebSearchProviderConfig,
    )
    from klaude_code.protocol import llm_param

    cases: list[str] = []
    values: list[Any] = [
        None,
        True,
        False,
        -1,
        0,
        1,
        1.0,
        0.5,
        "",
        "yes",
        "no",
        "off",
        "high",
        "x",
        "2.0",
        "10_000",
        "9e3",
    ]
    values.extend([[], {}, ["m"], [False], [1]])

    def exercise(schema: type[BaseModel], wrap: Callable[[dict[str, Any]], dict[str, Any]]) -> None:
        for key in schema.model_fields:
            cases.extend(json.dumps(wrap({key: value})) for value in values)

    def provider(fields: dict[str, Any]) -> dict[str, Any]:
        return {"provider_list": [{"provider_name": "custom", **fields}]}

    def model(fields: dict[str, Any]) -> dict[str, Any]:
        return provider({"model_list": [{"model_id": "upstream", **fields}]})

    exercise(UserConfig, lambda fields: fields)
    exercise(UserProviderConfig, provider)
    exercise(WebSearchConfig, lambda fields: {"web_search": fields})
    exercise(WebSearchProviderConfig, lambda fields: {"web_search": {"providers": [{"provider": "exa", **fields}]}})
    exercise(ModelConfig, model)
    exercise(llm_param.Thinking, lambda fields: model({"thinking": fields}))
    exercise(llm_param.Cost, lambda fields: model({"cost": fields}))
    exercise(llm_param.PeakCost, lambda fields: model({"cost": {"peak": fields}}))
    exercise(llm_param.OpenRouterProviderRouting, lambda fields: model({"provider_routing": fields}))
    exercise(llm_param.ModelSpeedOverride, lambda fields: model({"speeds": {"fast": fields}}))
    scalars = ["true", "True", "tRuE", "off", "offf", "1e3", "1e+3", "1.0e3", "1.0e+3", "2.9", "09", "002", "00"]
    scalars.extend(
        [
            "0009",
            "0x100",
            "0o11",
            "0b0101",
            "1_000",
            "1:23",
            "2026-01-01",
            "2026-11-11T09:13:00Z",
            "1.0.0",
            "1.0a",
            "2026-10",
        ]
    )
    scalars.extend(["!!str 100", "!!bool 'false'", "!!int '9'", "!!float '0.5'", "!!!foo 'a'"])
    cases.extend(f"theme: {scalar}" for scalar in scalars)
    actual = json.loads(run(binary, "validate", data=json.dumps(cases)))
    for source, accepted in zip(cases, actual, strict=True):
        try:
            UserConfig.model_validate(yaml.load(source, Loader=SAFE_YAML_LOADER))
        except AttributeError:
            # The Python model pre-validator assumes each model_list item is a mapping.
            assert "model_list" in source and not accepted, source
        except (ValueError, yaml.YAMLError):
            assert not accepted, f"Blood accepted an invalid config: {source}"
        else:
            assert accepted, f"Blood rejected a valid config: {source}"
    return len(cases)


def watch(binary: Path, stage: Path) -> None:
    home = stage / "watch"
    folder = home / ".klaude"
    folder.mkdir(parents=True)
    path = folder / "klaude-config.yaml"
    env = dict(os.environ, HOME=str(home), KLAUDE_CONFIG_TEST_HOME=str(home))
    with subprocess.Popen(
        [binary, "watch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, env=env
    ) as child:

        def tick(own_save: bool = False) -> dict[str, Any]:
            assert child.stdin and child.stdout
            child.stdin.write("u" if own_save else "p")
            child.stdin.flush()
            assert select.select([child.stdout], [], [], 10)[0], "watcher did not answer"
            line = child.stdout.readline()
            assert SECRET not in line
            return json.loads(line)

        assert tick()["revision"] == 1
        path.write_text("main_model: opus\n")
        assert tick()["notice"]["summary"] == "main model: none -> opus"
        path.write_text("main_model: nova\n")
        assert tick()["notice"]["summary"] == "main model: opus -> nova"
        assert tick(own_save=True)["notice"] is None
        assert tick()["revision"] == 3 and "theme: dark" in path.read_text()
        (folder / "klaude-auth.json").write_text(json.dumps({"env": {"OPENAI_API_KEY": SECRET}}))
        state = tick()
        assert state["notice"] == {"revision": 4, "summary": "no model changes"} and state["count"] > 0
        path.write_text("provider_list: [")
        state = tick()
        assert state["error"] and state["notice"] is None and state["revision"] == 4
        path.write_text("provider_list: [{provider_name: openai, disabled: true}]\n")
        state = tick()
        assert state["revision"] == 5 and state["count"] == 0 and state["disabled"] == "provider 'openai' is disabled"
        path.rename(stage / "watch-disabled.yaml")
        state = tick()
        assert state["revision"] == 6 and state["count"] > 0 and not state["disabled"]
        assert child.stdin
        child.stdin.close()
        assert child.wait(timeout=10) == 0


def check(stage: Path, binary: Path) -> None:
    import yaml

    from klaude_code.config import config_path, example_config_path, load_config
    from klaude_code.config.builtin_config import SUPPORTED_API_KEYS
    from klaude_code.config.loader import get_example_config

    assert not config_path.exists() and config_path.is_relative_to(stage)
    watch(binary, stage)
    validated = validation(binary)
    assert "no models available" in run(binary, "models")
    inventory(binary, load_config())
    roles(binary, load_config())
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text("main_model: unknown\n")
    roles(binary, load_config())
    config_path.rename(stage / "missing-model.yaml")
    os.environ["OPENAI_API_KEY"] = SECRET
    terminal(binary, load_config())
    os.environ.update({key.env_var: SECRET for key in SUPPORTED_API_KEYS})
    store = {
        "env": {
            "AWS_ACCESS_KEY_ID": SECRET,
            "AWS_SECRET_ACCESS_KEY": SECRET,
            "AWS_REGION": "test-region",
            "LOCAL_KEY": SECRET,
        },
        "chatgpt": {"client_id": "fixture", "access_token": SECRET, "refresh_token": SECRET, "expires_at": 1},
    }
    (config_path.parent / "klaude-auth.json").write_text(json.dumps(store))
    inventory(binary, load_config())
    checked = candidates(binary, load_config())
    queries = discovery(binary, load_config())
    for case in (
        "main_model: [gone, haiku, astra]\n",
        "main_model: gone\nfast_model: missing\ncompact_model: missing@openai\n",
        "main_model: astra\nsub_agent_models: {finder: unknown, general-purpose: missing, code-maintenance-reviewer: bad}\n",
        "main_model: astra\nfast_model: old@copilot\n",
    ):
        config_path.write_text(case)
        roles(binary, load_config())

    custom = """
main_model: [gone, local:fast, astra, haiku]
model_efforts: {local@custom: medium, gpt-6.3-astra@openai: high}
sub_agent_models:
  finder: local
  code-reviewer: missing
provider_list:
- provider_name: custom
  provider_label: Custom Label
  protocol: openai
  api_key: '${LOCAL_KEY|OPENAI_API_KEY}'
  model_list:
  - model_name: local
    model_id: local-upstream
    model_alias: [custom-alias]
    supported_efforts: [off, low, high]
    thinking: {reasoning_effort: low}
    speeds:
      fast: {service_tier: priority}
    cache_retention: long
    supports_vision: false
  - model_name: hidden
    model_id: disabled
    disabled: true
- provider_name: openai
  model_list:
  - model_name: gpt-6.3-astra
    model_id: overridden
    speeds:
      ultra: {service_tier: ultra, cost: {input: 42}}
- provider_name: youtu-anthropic
  disabled: false
"""
    config_path.write_text(custom)
    inventory(binary, load_config())
    roles(binary, load_config())
    checked += candidates(binary, load_config())
    queries += discovery(binary, load_config())
    mode = 0o640
    config_path.chmod(mode)
    run(binary, "select", "main", "astra")
    run(binary, "provider", "OPENAI", "disabled")
    run(binary, "update", data=json.dumps({"theme": "dark", "cache_warming": "off"}))
    stored = yaml.safe_load(config_path.read_text())
    assert config_path.stat().st_mode & 0o777 == mode
    assert stored["main_model"] == ["astra", "gone", "local:fast", "haiku"]
    assert stored["provider_list"][1]["disabled"] is True
    assert stored["provider_list"][2]["disabled"] is False
    assert len(stored["provider_list"]) == 3 and SECRET not in config_path.read_text()
    assert stored["provider_list"][0]["api_key"] == "${LOCAL_KEY|OPENAI_API_KEY}"
    assert stored["cache_warming"] == "off"
    inventory(binary, load_config())
    old_path = stage / "user config"
    config_path.rename(old_path)
    config_path.symlink_to(old_path)
    run(binary, "update", data='{"theme":"light","web_search":{"providers":[]}}')
    assert config_path.is_symlink() and old_path.stat().st_mode & 0o777 == mode
    assert load_config().theme == "light" and not load_config().web_search.providers
    invalid = "provider_list: [{provoder_name: broken}]"
    config_path.write_text(invalid)
    assert "did you mean 'provider_name'" in run(binary, "models", "--json", status=1)
    assert "Invalid config file" in run(binary, "update", data='{"theme":"dark"}', status=1)
    assert config_path.read_text() == invalid

    editor = stage / "fake editor"
    editor.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\ncat\n')
    editor.chmod(0o700)
    os.environ["EDITOR"] = f"'{editor}' --wait 'two words' ''"
    expected = ["--wait", "two words", "", str(config_path), "inherited"]
    assert run(binary, "config", data="inherited\n").splitlines()[-5:] == expected
    assert yaml.safe_load(example_config_path.read_text()) == get_example_config().model_dump(
        mode="json", exclude_none=True
    )
    config_path.rename(stage / "old-link")
    example_config_path.write_text("# keep my example\n")
    assert run(binary, "config").splitlines()[-1] == str(example_config_path)
    assert example_config_path.read_text() == "# keep my example\n"
    os.environ["EDITOR"] = "no-such-editor-1234"
    assert "not found" in run(binary, "config", status=1)
    os.environ["EDITOR"] = "/usr/bin/false"
    assert "Failed to open editor" in run(binary, "config", status=1)
    run(binary, "update", data='{"main_model":"astra"}')
    assert config_path.stat().st_mode & 0o777 == 0o600
    assert yaml.safe_load(config_path.read_text()) == {"main_model": "astra"}
    print(
        f"PASS {validated} validation cases, {checked} selector cases, {queries} discovery queries, role fallbacks and warnings, inventories, "
        "plain and PTY layouts, hot reload, updates, permissions, symlink and editor"
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="klaude-config-", dir="/tmp") as tmp:
        stage = Path(tmp)
        binary = build(stage)
        home = str(stage / "test home")
        os.environ.clear()
        os.environ.update(
            HOME=home,
            KLAUDE_CONFIG_TEST_HOME=home,
            KLAUDE_ASSETS=str(ROOT / "src/klaude_code"),
            PATH="/usr/bin:/bin",
            LANG="en_US.UTF-8",
            TERM="dumb",
        )
        check(stage, binary)
