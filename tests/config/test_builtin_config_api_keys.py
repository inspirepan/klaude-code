import pytest

from klaude_code.app.auth_flow import _match_supported_api_key
from klaude_code.config.builtin_config import SUPPORTED_API_KEYS, get_builtin_config
from klaude_code.config.config import parse_env_var_syntax
from klaude_code.tui.command.auth_selector import _api_key_source


def test_supported_api_keys_include_recent_providers() -> None:
    env_vars = {item.env_var for item in SUPPORTED_API_KEYS}

    assert "GEMINI_API_KEY" in env_vars
    assert "GOOGLE_API_KEY" not in env_vars
    assert "OPENCODE_GO_API_KEY" in env_vars
    assert "BRAVE_API_KEY" in env_vars
    assert "EXA_API_KEY" in env_vars


def test_supported_api_keys_have_unique_env_vars() -> None:
    env_vars = [env_var for item in SUPPORTED_API_KEYS for env_var in item.all_env_vars]
    assert len(env_vars) == len(set(env_vars))


def test_builtin_api_key_env_vars_match_supported_api_keys() -> None:
    """Every builtin provider/web-search ${...} api_key must be registered in SUPPORTED_API_KEYS."""
    builtin = get_builtin_config()
    registered_by_primary = {item.env_var: item.all_env_vars for item in SUPPORTED_API_KEYS}

    api_key_values: list[str] = [p.api_key for p in builtin.provider_list if p.api_key]
    if builtin.web_search is not None:
        api_key_values.extend(p.api_key for p in builtin.web_search.providers if p.api_key)

    for raw_value in api_key_values:
        expr, _ = parse_env_var_syntax(raw_value)
        assert expr is not None
        names = tuple(expr.split("|"))
        assert names[0] in registered_by_primary, f"{names[0]} missing from SUPPORTED_API_KEYS"
        assert registered_by_primary[names[0]] == names


def test_opencode_go_accepts_opencode_go_api_key_and_falls_back_to_opencode_api_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    builtin = get_builtin_config()

    monkeypatch.setenv("OPENCODE_API_KEY", "generic-key")
    assert builtin.get_model_config("deepseek-flash@opencode-go").api_key == "generic-key"

    monkeypatch.setenv("OPENCODE_GO_API_KEY", "go-key")
    assert builtin.get_model_config("deepseek-flash@opencode-go").api_key == "go-key"

    monkeypatch.delenv("OPENCODE_API_KEY")
    assert builtin.get_model_config("deepseek-flash@opencode-go").api_key == "go-key"


def test_auth_helpers_recognize_opencode_go_aliases_and_fallback_env_var(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for selector in ("opencode", "opencode-go", "OpenCode Go", "OPENCODE_GO_API_KEY", "OPENCODE_API_KEY"):
        matched = _match_supported_api_key(selector)
        assert matched is not None
        assert matched.env_var == "OPENCODE_GO_API_KEY"

    monkeypatch.setenv("OPENCODE_API_KEY", "generic-key")
    assert _api_key_source(("OPENCODE_GO_API_KEY", "OPENCODE_API_KEY")) == "env"
