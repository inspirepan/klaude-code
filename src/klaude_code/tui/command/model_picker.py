"""Interactive model selection for CLI."""

from __future__ import annotations

import sys
from dataclasses import dataclass
from enum import Enum

from klaude_code.config import build_model_catalog_entry
from klaude_code.config.loader import load_config
from klaude_code.config.model_matcher import match_model_from_config
from klaude_code.log import log


class ModelSelectStatus(Enum):
    SELECTED = "selected"
    CANCELLED = "cancelled"
    NO_MATCH = "no_match"
    NO_MODELS = "no_models"
    NON_TTY = "non_tty"
    ERROR = "error"


@dataclass
class ModelSelectResult:
    status: ModelSelectStatus
    model: str | None = None


def select_model_interactive(
    initial_search_text: str | None = None,
    highlighted_selectors: list[str] | None = None,
    initial_selector: str | None = None,
) -> ModelSelectResult:
    """Interactive single-choice model selector for CLI usage."""
    if initial_search_text is not None:
        initial_search_text = initial_search_text.strip() or None

    config = load_config()

    # Fast path: if the prefill uniquely matches a configured model, skip the picker.
    if initial_search_text:
        prefill_match = match_model_from_config(initial_search_text)
        if prefill_match.matched_model:
            return ModelSelectResult(status=ModelSelectStatus.SELECTED, model=prefill_match.matched_model)

    result = match_model_from_config(None)

    if result.error_message:
        return ModelSelectResult(status=ModelSelectStatus.NO_MODELS)

    if result.matched_model:
        return ModelSelectResult(status=ModelSelectStatus.SELECTED, model=result.matched_model)

    if result.filter_hint and not result.filtered_models:
        log("(no match)")
        return ModelSelectResult(status=ModelSelectStatus.NO_MATCH)

    # Non-interactive environments (CI/pipes) should never enter an interactive prompt.
    # If we couldn't resolve to a single model deterministically above, fail with a clear hint.
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        log(("Error: cannot use interactive model selection without a TTY", "red"))
        log(("Hint: pass --model <config-name> or set main_model in ~/.klaude/klaude-config.yaml", "yellow"))
        return ModelSelectResult(status=ModelSelectStatus.NON_TTY)

    # Interactive selection
    from klaude_code.tui.terminal.model_selector import select_model_modal

    catalog_models = [build_model_catalog_entry(m) for m in result.filtered_models]
    names = [m.selector for m in catalog_models]
    highlighted_set = {s for s in (highlighted_selectors or []) if s in names}

    try:
        total_count = len(catalog_models)
        if result.filter_hint:
            message = f"Switch Model ({total_count}, filtered by '{result.filter_hint}')"
        else:
            message = f"Switch Model ({total_count})"

        initial_raw = initial_selector
        if initial_raw is None:
            main_candidates = config.iter_model_config_candidates(config.main_model)
            initial_raw = main_candidates[0].selector if main_candidates else None
        initial_value = initial_raw
        initial_effort: str | None = None
        initial_speed: str | None = None
        if isinstance(initial_raw, str) and initial_raw:
            parsed = config.parse_model_selector_modifiers(initial_raw)
            if parsed is not None:
                initial_value, initial_effort, initial_speed = parsed

        picker_search_text = initial_search_text
        query_effort: str | None = None
        if picker_search_text:
            clean_query, query_effort, query_speed = config.split_search_query_modifiers(picker_search_text)
            picker_search_text = clean_query
            if query_speed is not None:
                initial_speed = query_speed

        choice = select_model_modal(
            models=catalog_models,
            message=message,
            pointer="→",
            initial_selector=initial_value,
            initial_effort=initial_effort,
            initial_speed=initial_speed,
            initial_search_text=picker_search_text,
            query_effort=query_effort,
            model_efforts=config.model_efforts,
            highlighted_selectors=highlighted_set,
            allow_save_default=False,
        )
        if choice is None:
            return ModelSelectResult(status=ModelSelectStatus.CANCELLED)
        if config.resolve_model_location_prefer_available(choice.selector) is not None:
            return ModelSelectResult(status=ModelSelectStatus.SELECTED, model=choice.selector)
    except KeyboardInterrupt:
        return ModelSelectResult(status=ModelSelectStatus.CANCELLED)
    except Exception as e:
        log((f"Failed to use prompt_toolkit for model selection: {e}", "yellow"))
        # Never return an unvalidated model name here.
        # If we can't interactively select, fall back to a known configured model.
        if result.matched_model and result.matched_model in names:
            return ModelSelectResult(status=ModelSelectStatus.SELECTED, model=result.matched_model)
        if isinstance(config.main_model, str) and config.main_model in names:
            return ModelSelectResult(status=ModelSelectStatus.SELECTED, model=config.main_model)
        main_candidates = config.iter_model_config_candidates(config.main_model)
        if main_candidates:
            selector = main_candidates[0].selector
            if selector in names:
                return ModelSelectResult(status=ModelSelectStatus.SELECTED, model=selector)

    return ModelSelectResult(status=ModelSelectStatus.ERROR)
