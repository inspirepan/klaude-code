from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from klaude_code.auth import base as auth_base
from klaude_code.tui.command import auth_selector
from klaude_code.tui.terminal.selector import SelectItem


def test_logout_selector_shows_removed_github_copilot_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    auth_file = tmp_path / "klaude-auth.json"
    auth_file.write_text(json.dumps({"github-copilot": {"access_token": "old"}}))
    selected_items: list[SelectItem[str]] = []

    def _select_one(*, items: list[SelectItem[str]], **_: Any) -> str | None:
        selected_items.extend(items)
        return items[0].value if items else None

    monkeypatch.setattr(auth_base, "KLAUDE_AUTH_FILE", auth_file)
    monkeypatch.setattr(auth_selector, "_get_oauth_auth_state", lambda _provider: (False, False))
    monkeypatch.setattr(auth_selector, "select_one", _select_one)

    selected = auth_selector.select_provider(include_api_keys=False, configured_only=True)

    assert selected == "github-copilot"
    assert [item.value for item in selected_items] == ["github-copilot"]
    title_text = "".join(text for _style, text in selected_items[0].title)
    assert "cleanup only" in title_text


def test_selector_excludes_removed_xai_and_vertex(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_items: list[SelectItem[str]] = []

    def _select_one(*, items: list[SelectItem[str]], **_: Any) -> str | None:
        selected_items.extend(items)
        return None

    monkeypatch.setattr(auth_selector, "select_one", _select_one)
    monkeypatch.setattr(auth_selector, "_get_oauth_auth_state", lambda _provider: (False, False))
    monkeypatch.setattr(auth_selector, "_aws_bedrock_source", lambda: None)
    monkeypatch.setattr(auth_selector, "_api_key_source", lambda _env_var: None)

    auth_selector.select_provider(include_api_keys=True, configured_only=False)

    values = {item.value for item in selected_items}
    assert "chatgpt" in values
    assert "xai" not in values
    assert "google-vertex" not in values
    assert "MINIMAX_API_KEY" not in values
