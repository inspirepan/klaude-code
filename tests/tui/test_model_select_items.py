from __future__ import annotations

import pytest

from klaude_code.config.builtin_config import get_builtin_config
from klaude_code.config.config import ModelEntry
from klaude_code.config.model_catalog import build_model_catalog_entry
from klaude_code.protocol import llm_param
from klaude_code.protocol.model_catalog import ModelCatalogEntry
from klaude_code.tui.terminal.selector import SelectItem, _filter_items, build_model_select_items


def _title_text(item: SelectItem[str]) -> str:
    return "".join(text for _, text in item.title)


def test_build_model_select_items_uses_label_and_keeps_existing_search_terms() -> None:
    models = [
        ModelEntry(
            model_name="kimi",
            model_label="Kimi Free Edition",
            model_alias=["moonshot-k2"],
            model_id="kimi-k2.5-free",
            provider="opencode-zen",
        ),
        ModelEntry(
            model_name="minimax",
            model_id="minimax-m2.5-free",
            provider="opencode-zen",
            thinking=llm_param.Thinking(budget_tokens=2048),
            supports_vision=False,
        ),
    ]

    items = build_model_select_items(models)

    assert _title_text(items[0]) == "opencode-zen\n"
    assert _title_text(items[1]) == "  Kimi Free Edition\n"
    assert _title_text(items[2]) == "  minimax · thinking budget 2048 · no vision\n"
    assert items[1].value == "kimi@opencode-zen"
    for query in (
        "kimi free edition",
        "edition opencode-zen",
        "kimi",
        "kimi-k2.5-free",
        "moonshot-k2",
        "kimi@opencode-zen",
    ):
        assert _filter_items(items, query) == ([0, 1], True)
    assert _filter_items(items, "edition@opencode-zen") == ([], False)


@pytest.mark.parametrize(
    ("query", "expected_selector"),
    [
        ("google/gemini-3.5-flash-lite", "gemini-flash-lite@openrouter"),
        ("v4.1-flash", "deepseek-flash@opencode-go"),
    ],
)
def test_legacy_model_search_keeps_its_provider_match(query: str, expected_selector: str) -> None:
    local_entries = get_builtin_config().iter_model_entries()
    catalog_entries = [build_model_catalog_entry(entry) for entry in local_entries]

    for entries in (local_entries, catalog_entries):
        items = build_model_select_items(entries)
        indices, matched = _filter_items(items, query)

        assert matched
        assert [items[i].value for i in indices if items[i].selectable] == [expected_selector]


@pytest.mark.parametrize(
    ("query", "expected_selectors"),
    [
        ("DeepSeek V4.1 Flash", ["deepseek-flash@deepseek", "deepseek-flash@opencode-go"]),
        (" deepseek  v4.1 FLASH ", ["deepseek-flash@deepseek", "deepseek-flash@opencode-go"]),
        ("deepseek-v4.1-flash", ["deepseek-flash@opencode-go"]),
        ("deepseek-flash@opencode-go", ["deepseek-flash@opencode-go"]),
    ],
)
def test_model_label_search_includes_all_exact_matches_despite_raw_id_overlap(
    query: str, expected_selectors: list[str]
) -> None:
    local_entries = [
        entry
        for entry in get_builtin_config().iter_model_entries()
        if entry.selector in {"deepseek-flash@deepseek", "deepseek-flash@opencode-go"}
    ]
    local_entries.append(
        ModelEntry(model_name="preview", model_label="DeepSeek V4.1 Flash Preview", provider="deepseek")
    )
    catalog_entries = [build_model_catalog_entry(entry) for entry in local_entries]

    for entries in (local_entries, catalog_entries):
        items = build_model_select_items(entries)
        indices, matched = _filter_items(items, query)

        assert matched
        assert [items[i].value for i in indices if items[i].selectable] == expected_selectors


def test_provider_label_is_displayed_and_searchable_without_changing_selector() -> None:
    local_entries = [
        entry
        for entry in get_builtin_config().iter_model_entries()
        if entry.provider == "moonshot-ai" and entry.model_name == "kimi"
    ]
    catalog_entries = [build_model_catalog_entry(entry) for entry in local_entries]

    for entries in (local_entries, catalog_entries):
        items = build_model_select_items(entries)
        assert _title_text(items[0]) == "Moonshot Global\n"
        assert items[1].value == "kimi@moonshot-ai"
        for query in ("moonshot global", "kimi global", "moonshot-ai", "kimi@moonshot-ai"):
            assert _filter_items(items, query) == ([0, 1], True)
        assert _filter_items(items, "kimi@global") == ([], False)


def test_build_model_select_items_omits_verbose_params_and_shows_clean_effort_speed() -> None:
    entries = [
        ModelCatalogEntry(
            selector="gpt-6.2-astra@openai",
            model_name="gpt-6.2-astra",
            model_label="GPT 6.2 Astra",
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
            model_label="Claude Opus 5.5",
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
            model_label="Gemini 4 Neon",
            provider="google",
            model_id="gemini-4-neon",
            params=["reasoning medium"],
            supported_efforts=["low", "medium", "high", "xhigh"],
            default_effort="medium",
            supported_speeds=[],
        ),
    ]

    items = build_model_select_items(entries)
    assert _title_text(items[1]) == "  GPT 6.2 Astra · medium\n"
    assert _title_text(items[3]) == "  Claude Opus 5.5 · high\n"
    assert _title_text(items[5]) == "  Gemini 4 Neon · medium\n"

    astra_selector = "gpt-6.2-astra@openai"
    fast_items = build_model_select_items(
        entries,
        current_selector=astra_selector,
        highlighted_selectors={astra_selector},
        effort_for_selector=lambda _sel: "high",
        speed_for_selector=lambda sel: "fast" if sel == astra_selector else None,
    )
    assert _title_text(fast_items[1]) == "★ GPT 6.2 Astra · high · fast · (current)\n"
    assert _title_text(fast_items[3]) == "  Claude Opus 5.5 · high\n"


def test_builtin_model_labels_reach_both_selector_sources() -> None:
    expected = {
        "gpt-6.2-sol@openai": ("GPT 6.2 Sol", "medium"),
        "gpt-6.2-sol-pro@openai": ("GPT 6.2 Sol Pro", "max"),
        "gemini-4-hydrogen@openrouter": ("Gemini 4 Hydrogen", "medium"),
    }
    builtin_entries = get_builtin_config().iter_model_entries()
    assert all(entry.model_label for entry in builtin_entries)
    local_entries = [entry for entry in builtin_entries if entry.selector in expected]
    catalog_entries = [build_model_catalog_entry(entry) for entry in local_entries]
    assert {entry.selector: entry.model_label for entry in catalog_entries} == {
        selector: label for selector, (label, _) in expected.items()
    }

    for entries in (local_entries, catalog_entries):
        rows = {item.value: _title_text(item) for item in build_model_select_items(entries) if item.selectable}
        assert rows == {selector: f"  {label} · {effort}\n" for selector, (label, effort) in expected.items()}
