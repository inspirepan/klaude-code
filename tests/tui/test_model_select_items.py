from __future__ import annotations

from types import SimpleNamespace

from klaude_code.protocol import llm_param
from klaude_code.tui.terminal.selector import SelectItem, build_model_select_items


def _title_text(item: SelectItem[str]) -> str:
    return "".join(text for _, text in item.title)


def test_build_model_select_items_hides_provider_on_each_model_row() -> None:
    models = [
        SimpleNamespace(
            model_name="kimi",
            model_id="kimi-k2.5-free",
            provider="opencode-zen",
            selector="kimi@opencode-zen",
            thinking=None,
            effort=None,
            verbosity=None,
            fast_mode=False,
            cache_retention=None,
            provider_routing=None,
            supports_vision=True,
        ),
        SimpleNamespace(
            model_name="minimax",
            model_id="minimax-m2.5-free",
            provider="opencode-zen",
            selector="minimax@opencode-zen",
            thinking=llm_param.Thinking(budget_tokens=2048),
            effort=None,
            verbosity=None,
            fast_mode=False,
            cache_retention=None,
            provider_routing=None,
            supports_vision=True,
        ),
    ]

    items = build_model_select_items(models)

    header_text = _title_text(items[0]).lower()
    kimi_text = _title_text(items[1])
    minimax_text = _title_text(items[2])

    assert "opencode-zen (2)" in header_text
    assert "→ kimi-k2.5-free" in kimi_text
    assert "→ minimax-m2.5-free" in minimax_text
    assert "opencode-zen" not in kimi_text
    assert "opencode-zen" not in minimax_text
    assert "thinking budget 2048" in minimax_text


def test_build_model_select_items_omits_verbose_params_and_shows_clean_effort_speed() -> None:
    from klaude_code.protocol.model_catalog import ModelCatalogEntry

    entries = [
        ModelCatalogEntry(
            selector="gpt-6.2-astra@openai",
            model_name="gpt-6.2-astra",
            provider="openai",
            model_id="gpt-6.2-astra",
            params=["reasoning medium", "summary concise", "verbosity low"],
            supported_efforts=["low", "medium", "high", "xhigh", "max"],
            default_effort="medium",
            supported_speeds=["fast"],
        ),
        ModelCatalogEntry(
            selector="opus@anthropic",
            model_name="opus",
            provider="anthropic",
            model_id="claude-opus-5-5",
            params=["adaptive thinking", "effort high"],
            supported_efforts=["low", "medium", "high", "max"],
            default_effort="high",
            supported_speeds=["fast"],
        ),
        ModelCatalogEntry(
            selector="gemini-4-neon@google",
            model_name="gemini-4-neon",
            provider="google",
            model_id="gemini-4-neon",
            params=["reasoning medium"],
            supported_efforts=["low", "medium", "high", "xhigh"],
            default_effort="medium",
            supported_speeds=[],
        ),
    ]

    items = build_model_select_items(entries)
    astra_text = _title_text(items[1])
    opus_text = _title_text(items[3])
    neon_text = _title_text(items[5])

    assert "gpt-6.2-astra" in astra_text
    assert "→" not in astra_text  # model_id == model_name is not repeated
    assert "medium · standard" in astra_text
    for noise in ("reasoning", "summary", "concise", "verbosity", "low", "speeds", "fast"):
        assert noise not in astra_text

    assert "→ claude-opus-5-5 · high · standard" in opus_text
    assert "adaptive thinking" not in opus_text
    assert "effort" not in opus_text

    assert "medium" in neon_text
    assert "standard" not in neon_text  # no speed tiers configured

    # Active speed override highlights fast instead of standard.
    fast_items = build_model_select_items(
        entries,
        effort_for_selector=lambda _sel: "high",
        speed_for_selector=lambda sel: "fast" if sel == "gpt-6.2-astra@openai" else None,
    )
    assert "high · fast" in _title_text(fast_items[1])
