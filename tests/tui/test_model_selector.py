"""Tests for unified Switch Model picker (effort slider, speed toggle, Ctrl+S, Shift+Tab)."""

from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest
from prompt_toolkit.application import Application, create_app_session
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.input import DummyInput
from prompt_toolkit.keys import Keys
from prompt_toolkit.output import DummyOutput

from klaude_code.protocol.llm_param import EffortLevel
from klaude_code.protocol.model_catalog import ModelCatalogEntry
from klaude_code.tui.input.key_bindings import create_key_bindings
from klaude_code.tui.terminal import model_selector
from klaude_code.tui.terminal.model_selector import (
    ModelPickerState,
    ModelSelectionResult,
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


def test_model_picker_keeps_effort_per_row_and_speed_across_rows() -> None:
    infos = build_model_option_infos(_sample_catalog())
    state = ModelPickerState(infos, initial_efforts={"gemini-4-neon@google": "xhigh"}, initial_speed="ultra")

    # On gemini-4-neon: xhigh stays xhigh, no speeds -> standard
    assert state.active_effort("gemini-4-neon@google") == "xhigh"
    assert state.active_speed("gemini-4-neon@google") is None
    assert state.resolve_selector("gemini-4-neon@google") == "gemini-4-neon:xhigh@google"

    # Moving to opus uses its own default; ultra unsupported -> standard
    assert state.active_effort("opus@anthropic") == "high"
    assert state.active_speed("opus@anthropic") is None
    assert state.resolve_selector("opus@anthropic") == "opus@anthropic"

    # Moving to gpt-6.2-astra: ultra is supported and preserved
    assert state.active_effort("gpt-6.2-astra@openai") == "medium"
    assert state.active_speed("gpt-6.2-astra@openai") == "ultra"
    assert state.resolve_selector("gpt-6.2-astra@openai") == "gpt-6.2-astra:ultra@openai"

    # Left/right steps effort on slider and clamps at ends
    assert state.step_effort("gemini-4-neon@google", +1) is False  # already at xhigh
    assert state.step_effort("gemini-4-neon@google", -1) is True
    assert state.active_effort("opus@anthropic") == "high"
    assert state.step_effort("opus@anthropic", +1) is True
    assert state.active_effort("gemini-4-neon@google") == "high"
    assert state.active_effort("opus@anthropic") == "max"

    # Cycling speed on gpt-6.2-astra: ultra -> standard -> fast -> ultra
    assert state.cycle_speed("gpt-6.2-astra@openai") is True
    assert state.active_speed("gpt-6.2-astra@openai") is None
    assert state.cycle_speed("gpt-6.2-astra@openai") is True
    assert state.active_speed("gpt-6.2-astra@openai") == "fast"
    assert state.resolve_selector("gpt-6.2-astra@openai") == "gpt-6.2-astra:fast@openai"

    # Fixed-effort model ignores effort stepping and speed cycling
    assert state.step_effort("gpt-6-luna@openai", +1) is False
    assert state.cycle_speed("gpt-6-luna@openai") is False
    assert state.resolve_selector("gpt-6-luna@openai") == "gpt-6-luna@openai"


def test_model_picker_confirmation_preserves_unedited_session_effort() -> None:
    infos = build_model_option_infos(_sample_catalog())
    neon = "gemini-4-neon@google"
    opus = "opus@anthropic"
    astra = "gpt-6.2-astra@openai"
    presets: dict[str, EffortLevel] = {neon: "max", opus: "low", astra: "high"}
    state = ModelPickerState(infos, initial_efforts={astra: "max"}, model_efforts=presets)
    assert state.selection(astra, save_as_default=False) == ModelSelectionResult(selector="gpt-6.2-astra:max@openai")
    # Ignore a saved preset the model no longer supports.
    assert state.active_effort(neon) == "medium"
    assert state.step_effort(neon, -1)
    assert state.step_effort(opus, +1)

    enter = state.selection(astra, save_as_default=False)
    assert enter.selector == "gpt-6.2-astra:max@openai"
    assert not enter.save_as_default
    assert enter.model_efforts is not None
    assert enter.model_efforts == {neon: "low", opus: "medium"}

    saved = state.selection(astra, save_as_default=True)
    assert saved.selector == enter.selector
    assert saved.save_as_default
    assert saved.model_efforts == {neon: "low", opus: "medium", astra: "max"}
    fixed = state.selection("gpt-6-luna@openai", save_as_default=False)
    assert fixed.model_efforts == {neon: "low", opus: "medium"}

    reopened = ModelPickerState(infos, model_efforts={**presets, **enter.model_efforts})
    assert reopened.resolve_selector(neon) == "gemini-4-neon:low@google"
    assert reopened.resolve_selector(opus) == "opus:medium@anthropic"
    assert reopened.resolve_selector(astra) == "gpt-6.2-astra:high@openai"


def test_model_modal_query_effort_applies_only_to_the_matching_row(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True))

    def interact(app: Application[ModelSelectionResult | None], _closed: object) -> ModelSelectionResult:
        assert app.key_bindings is not None
        exit_modal = Mock()
        event = cast(Any, SimpleNamespace(app=SimpleNamespace(exit=exit_modal, invalidate=Mock())))

        def press(key: Keys) -> None:
            assert app.key_bindings is not None
            app.key_bindings.get_bindings_for_keys((key,))[-1].handler(event)

        press(Keys.Enter)
        exit_modal.assert_called_once_with(
            result=ModelSelectionResult(selector="opus:max@anthropic", model_efforts={"opus@anthropic": "max"})
        )
        exit_modal.reset_mock()

        press(Keys.Down)
        press(Keys.Enter)
        exit_modal.assert_called_once_with(
            result=ModelSelectionResult(selector="opus:high@openrouter", model_efforts={"opus@openrouter": "high"})
        )
        exit_modal.reset_mock()

        press(Keys.Escape)  # Clear the filter to reach other rows.
        press(Keys.Enter)
        exit_modal.assert_called_once_with(result=ModelSelectionResult(selector="gemini-4-neon@google"))
        exit_modal.reset_mock()

        press(Keys.Right)  # Live medium -> high on Gemini, not Opus.
        press(Keys.Down)
        press(Keys.ControlS)
        return exit_modal.call_args.kwargs["result"]

    monkeypatch.setattr(model_selector, "run_modal", interact)
    with create_app_session(input=DummyInput(), output=DummyOutput()):
        result = model_selector.select_model_modal(
            models=[
                *_sample_catalog(),
                ModelCatalogEntry(
                    selector="opus@openrouter",
                    model_name="opus",
                    provider="openrouter",
                    supported_efforts=["medium", "high"],
                    default_effort="medium",
                ),
            ],
            initial_selector="gemini-4-neon@google",
            initial_effort="medium",
            initial_search_text="opus",
            query_effort="max",
        )
    assert result == ModelSelectionResult(
        selector="opus:max@anthropic",
        save_as_default=True,
        model_efforts={"gemini-4-neon@google": "high", "opus@anthropic": "max"},
    )


@pytest.mark.parametrize("confirm", [Keys.Enter, Keys.Escape])
def test_startup_model_picker_does_not_save_efforts(monkeypatch: pytest.MonkeyPatch, confirm: Keys) -> None:
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(sys, "stdout", SimpleNamespace(isatty=lambda: True))

    def interact(app: Application[ModelSelectionResult | None], _closed: object) -> ModelSelectionResult | None:
        assert app.key_bindings is not None
        exit_modal = Mock()
        event = cast(Any, SimpleNamespace(app=SimpleNamespace(exit=exit_modal, invalidate=Mock())))
        for key in (Keys.Right, Keys.ControlS, confirm):
            app.key_bindings.get_bindings_for_keys((key,))[-1].handler(event)
        exit_modal.assert_called_once()
        return exit_modal.call_args.kwargs["result"]

    monkeypatch.setattr(model_selector, "run_modal", interact)
    with create_app_session(input=DummyInput(), output=DummyOutput()):
        result = model_selector.select_model_modal(models=_sample_catalog(), allow_save_default=False)
    expected = ModelSelectionResult(selector="gemini-4-neon:high@google") if confirm == Keys.Enter else None
    assert result == expected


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
