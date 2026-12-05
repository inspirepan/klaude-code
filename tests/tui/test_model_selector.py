"""Tests for unified Switch Model picker (effort slider, speed toggle, Ctrl+S, Shift+Tab)."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.keys import Keys

from klaude_code.protocol.model_catalog import ModelCatalogEntry
from klaude_code.tui.input.key_bindings import create_key_bindings
from klaude_code.tui.terminal.model_selector import (
    ModelPickerState,
    build_effort_bar_tokens,
    build_model_option_infos,
    build_model_picker_hints,
    build_speed_bar_tokens,
)


def _sample_catalog() -> list[ModelCatalogEntry]:
    return [
        ModelCatalogEntry(
            selector="gemini-4-neon@google",
            model_name="gemini-4-neon",
            provider="google",
            model_id="gemini-4-neon",
            supported_efforts=["low", "medium", "high", "xhigh"],
            default_effort="medium",
        ),
        ModelCatalogEntry(
            selector="opus@anthropic",
            model_name="opus",
            provider="anthropic",
            model_id="claude-opus-5-5",
            supported_efforts=["low", "medium", "high", "max"],
            default_effort="high",
            supported_speeds=["fast"],
        ),
        ModelCatalogEntry(
            selector="gpt-6.2-astra@openai",
            model_name="gpt-6.2-astra",
            provider="openai",
            model_id="gpt-6.2-astra",
            supported_efforts=["low", "medium", "high", "xhigh", "max"],
            default_effort="medium",
            supported_speeds=["fast", "ultra"],
        ),
        ModelCatalogEntry(
            selector="gpt-6-luna@openai",
            model_name="gpt-6-luna",
            provider="openai",
            model_id="gpt-6-luna",
            supported_efforts=[],
            default_effort="low",
        ),
    ]


def _plain(tokens: list[tuple[str, str]] | list[Any]) -> str:
    return "".join(item[1] for item in tokens)


def test_model_picker_state_pi_style_effort_clamping_and_speed_cycling() -> None:
    infos = build_model_option_infos(_sample_catalog())
    state = ModelPickerState(infos, initial_effort="xhigh", initial_speed="ultra")

    # On gemini-4-neon: xhigh stays xhigh, no speeds -> standard
    assert state.active_effort("gemini-4-neon@google") == "xhigh"
    assert state.active_speed("gemini-4-neon@google") is None
    assert state.resolve_selector("gemini-4-neon@google") == "gemini-4-neon:xhigh@google"

    # Moving to opus: xhigh clamps to max, ultra unsupported -> standard
    assert state.active_effort("opus@anthropic") == "max"
    assert state.active_speed("opus@anthropic") is None
    assert state.resolve_selector("opus@anthropic") == "opus:max@anthropic"

    # Moving to gpt-6.2-astra: ultra is supported and preserved
    assert state.active_effort("gpt-6.2-astra@openai") == "xhigh"
    assert state.active_speed("gpt-6.2-astra@openai") == "ultra"
    assert state.resolve_selector("gpt-6.2-astra@openai") == "gpt-6.2-astra:xhigh:ultra@openai"

    # Left/right steps effort on slider and clamps at ends
    assert state.step_effort("gemini-4-neon@google", +1) is False  # already at xhigh
    assert state.step_effort("gemini-4-neon@google", -1) is True
    assert state.active_effort("gemini-4-neon@google") == "high"
    assert state.active_effort("opus@anthropic") == "high"
    # Selecting opus default effort ("high") omits redundant :high suffix
    assert state.resolve_selector("opus@anthropic") == "opus@anthropic"

    # Cycling speed on gpt-6.2-astra: ultra -> standard -> fast -> ultra
    assert state.cycle_speed("gpt-6.2-astra@openai") is True
    assert state.active_speed("gpt-6.2-astra@openai") is None
    assert state.cycle_speed("gpt-6.2-astra@openai") is True
    assert state.active_speed("gpt-6.2-astra@openai") == "fast"
    assert state.resolve_selector("gpt-6.2-astra@openai") == "gpt-6.2-astra:high:fast@openai"

    # Fixed-effort model ignores effort stepping and speed cycling
    assert state.step_effort("gpt-6-luna@openai", +1) is False
    assert state.cycle_speed("gpt-6-luna@openai") is False
    assert state.resolve_selector("gpt-6-luna@openai") == "gpt-6-luna@openai"


def test_effort_slider_speed_row_and_keyboard_hints_render_controls() -> None:
    infos = build_model_option_infos(_sample_catalog())

    astra = infos["gpt-6.2-astra@openai"]
    effort_text = _plain(build_effort_bar_tokens(astra, "high"))
    assert "Effort" in effort_text
    assert "◎" in effort_text
    assert "low" in effort_text and "medium" in effort_text and "high" in effort_text and "max" in effort_text

    speed_text = _plain(build_speed_bar_tokens(astra, "fast"))
    assert "Speed" in speed_text
    assert "standard" in speed_text and "fast" in speed_text and "ultra" in speed_text
    assert "tab" in speed_text

    hints_text = _plain(build_model_picker_hints(astra, allow_save_default=True, columns=120))
    assert "↑/↓ Navigate" in hints_text
    assert "←/→ Effort" in hints_text
    assert "tab Speed" in hints_text
    assert "enter Select" in hints_text
    assert "ctrl-s Save default" in hints_text
    assert "esc Cancel" in hints_text

    # Model without speeds omits Speed row and tab hint
    neon = infos["gemini-4-neon@google"]
    assert build_speed_bar_tokens(neon, None) == []
    neon_hints = _plain(build_model_picker_hints(neon, allow_save_default=True, columns=120))
    assert "tab Speed" not in neon_hints
    assert "←/→ Effort" in neon_hints

    # Fixed-effort model shows fixed label and omits ←/→ hint
    luna = infos["gpt-6-luna@openai"]
    assert "(fixed)" in _plain(build_effort_bar_tokens(luna, "low"))
    assert "←/→ Effort" not in _plain(build_model_picker_hints(luna, allow_save_default=False, columns=120))


def test_shift_tab_key_binding_triggers_cycle_effort() -> None:
    cycled = Mock()
    kb = create_key_bindings(
        capture_clipboard_tag=lambda: None,
        cycle_effort=cycled,
    )

    matching = [b for b in kb.bindings if b.keys == (Keys.BackTab,)]
    assert len(matching) == 1

    buf = Buffer(document=Document(""))
    event = SimpleNamespace(current_buffer=buf, app=SimpleNamespace(invalidate=Mock()))
    matching[0].handler(cast(Any, event))
    cycled.assert_called_once()


def test_footer_height_stays_constant_across_all_model_capabilities() -> None:
    from klaude_code.tui.terminal.model_selector import _build_footer_tokens, _footer_row_count

    infos = build_model_option_infos(_sample_catalog())
    state = ModelPickerState(infos)

    for columns in (55, 80, 120):
        row_counts = {
            _footer_row_count(_build_footer_tokens(state, sel, allow_save_default=True, columns=columns))
            for sel in (*infos.keys(), None)
        }
        assert len(row_counts) == 1, f"footer height varied at columns={columns}: {row_counts}"
