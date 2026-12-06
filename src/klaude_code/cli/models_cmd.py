"""Read-only discovery and rich display of locally configured models."""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import typer
from rich.console import Console
from rich.text import Text

from klaude_code.config.config import ModelConfig, ModelPreference, ProviderConfig
from klaude_code.config.sub_agent_model import SubAgentModelResolver
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme

if TYPE_CHECKING:
    from klaude_code.config import Config

_MIN_INLINE_ANNOTATION_WIDTH = 32
_STACKED_CONTINUATION_INDENT = 4


@dataclass(frozen=True, slots=True)
class _ModelDisplayRow:
    alias: Text
    model_id: Text
    segments: list[Text]
    selector: Text | None


def _build_provider_header(provider: ProviderConfig, *, show_provider_id: bool = False) -> Text:
    """Build single-line provider summary shown above the model tree."""
    provider_available = (not provider.disabled) and (not provider.is_api_key_missing())

    header = Text()
    provider_label = provider.provider_label or provider.provider_name
    header.append(provider_label, style=ThemeKey.CONFIG_PROVIDER)

    details: list[Text] = []
    if show_provider_id and provider_label != provider.provider_name:
        details.append(Text(provider.provider_name, style="dim"))
    details.append(Text(provider.protocol.value, style="dim"))

    if provider.disabled:
        details.append(Text("disabled", style="dim"))
    elif not provider_available:
        details.append(Text("unavailable", style=ThemeKey.CONFIG_STATUS_ERROR))

    for detail in details:
        header.append(" · ", style="dim")
        header.append_text(detail)

    return header


def _get_model_params_display(model: ModelConfig, *, dim: bool = False) -> list[Text]:
    """Get concise capability display elements for a model row.

    Highlights the default effort within ``supported_efforts``, lists supported
    speed tiers (``speed fast``), and omits verbose protocol noise.
    """
    label_style = "dim" if dim else ThemeKey.CONFIG_PARAM_LABEL
    value_style = "dim" if dim else ThemeKey.CONFIG_PARAM_VALUE
    parts: list[Text] = []

    reasoning_mode = model.thinking.reasoning_mode if model.thinking else None
    default_effort = model.effective_effort

    if reasoning_mode:
        label = f"{reasoning_mode} {default_effort}" if default_effort else reasoning_mode
        parts.append(Text(label, style=label_style))
    elif len(model.supported_efforts) > 1:
        effort_text = Text("effort ", style=label_style)
        for idx, level in enumerate(model.supported_efforts):
            if idx > 0:
                effort_text.append("/", style="dim")
            effort_text.append(level, style=value_style if level == default_effort else label_style)
        parts.append(effort_text)
    elif default_effort:
        parts.append(Text(default_effort, style=label_style))

    if model.thinking and model.thinking.budget_tokens:
        parts.append(Text(f"thinking budget {model.thinking.budget_tokens}", style=label_style))

    if model.speeds:
        speed_text = Text("speed ", style=label_style)
        for idx, tier in enumerate(model.speeds):
            if idx > 0:
                speed_text.append("/", style="dim")
            speed_text.append(tier, style=label_style)
        parts.append(speed_text)
    elif model.speed:
        parts.append(Text(f"{model.speed} mode", style=label_style))
    elif model.fast_mode:
        parts.append(Text("fast mode", style=label_style))

    if model.cache_retention:
        parts.append(Text(f"cache retention {model.cache_retention}", style=label_style))

    if not model.supports_vision:
        parts.append(Text("no vision", style=label_style))

    return parts


def _pad_text_right(text: Text, width: int) -> Text:
    """Pad rich Text to a fixed display width (monospace cells)."""
    out = text.copy()
    pad = max(0, width - out.cell_len)
    if pad:
        out.append(" " * pad)
    return out


def _wrap_segments(segments: list[Text], max_width: int) -> list[Text]:
    """Pack ``·``-separated segments onto lines without breaking mid-segment."""
    if not segments:
        return []
    limit = max(1, max_width)
    sep = Text(" · ", style="dim")
    sep_len = sep.cell_len

    lines: list[Text] = []
    current = Text()
    for seg in segments:
        if not seg.plain:
            continue
        if not current.plain:
            current.append_text(seg)
            continue
        if current.cell_len + sep_len + seg.cell_len <= limit:
            current.append_text(sep)
            current.append_text(seg)
        else:
            lines.append(current)
            current = seg.copy()
    if current.plain:
        lines.append(current)
    return lines


def _format_row_identity(row: _ModelDisplayRow, arrow_alias_width: int) -> Text:
    """Format model alias and optional ``→ model_id`` when they differ."""
    if not row.model_id.plain:
        return row.alias.copy()
    ident = _pad_text_right(row.alias, arrow_alias_width)
    ident.append(" → ", style="dim")
    ident.append_text(row.model_id)
    return ident


def _build_model_display_rows(
    provider: ProviderConfig,
    config: Config,
    *,
    include_disabled: bool = True,
) -> list[_ModelDisplayRow]:
    """Build structured display rows per model under a provider."""
    provider_disabled = provider.disabled
    provider_available = (not provider_disabled) and (not provider.is_api_key_missing())

    def _resolve_selector(value: str, *, available_only: bool) -> str | None:
        if not value:
            return None
        parsed = config.parse_model_selector_modifiers(value, prefer_available=available_only)
        if parsed is not None:
            if available_only and config.resolve_model_location_prefer_available(value) is None:
                return None
            return parsed[0]
        try:
            resolved = (
                config.resolve_model_location_prefer_available(value)
                if available_only
                else config.resolve_model_location(value)
            )
        except ValueError:
            return None
        if resolved is None:
            return None
        return f"{resolved[0]}@{resolved[1]}"

    def _resolve_model_preference(value: ModelPreference) -> str | None:
        if value is None:
            return None
        candidates = value if isinstance(value, list) else [value]
        for available_only in (True, False):
            for candidate in candidates:
                result = _resolve_selector(candidate, available_only=available_only)
                if result is not None:
                    return result
        return None

    default_selector = _resolve_model_preference(config.main_model)

    model_to_agents: dict[str, list[str]] = {}
    for agent_role, model_name in (config.sub_agent_models or {}).items():
        selector = _resolve_model_preference(model_name)
        if selector is None:
            continue
        model_to_agents.setdefault(selector, []).append(agent_role)

    fallback_roles = [
        info.profile.name
        for info in SubAgentModelResolver(config).get_available_sub_agents()
        if info.falls_back_to_main
    ]

    model_rows: list[_ModelDisplayRow] = []

    for model in provider.model_list:
        if model.disabled and not include_disabled:
            continue
        roles: list[str] = []
        display_name = model.model_label or model.model_name
        selector = f"{model.model_name}@{provider.provider_name}"
        show_model_id = not model.model_label and bool(model.model_id) and model.model_id != model.model_name

        if provider_disabled:
            name = Text(display_name, style="dim strike")
            model_id = Text(model.model_id or "", style="dim") if show_model_id else Text()
            param_parts = _get_model_params_display(model, dim=True)
        elif not provider_available:
            name = Text(display_name, style="dim")
            model_id = Text(model.model_id or "", style="dim") if show_model_id else Text()
            param_parts = _get_model_params_display(model, dim=True)
        elif model.disabled:
            name = Text.assemble(
                (display_name, "dim strike"),
                (" (disabled)", "dim"),
            )
            model_id = Text(model.model_id or "", style="dim") if show_model_id else Text()
            param_parts = _get_model_params_display(model, dim=True)
        else:
            if selector == default_selector:
                roles.append("main")
                roles.extend(f"{role} (fallback)" for role in fallback_roles)
            if selector in model_to_agents:
                roles.extend(role.lower() for role in model_to_agents[selector])
            if roles:
                roles = list(dict.fromkeys(roles))

            name = Text(
                display_name,
                style=ThemeKey.CONFIG_STATUS_PRIMARY if roles else ThemeKey.CONFIG_ITEM_NAME,
            )
            model_id = Text(model.model_id or "", style=ThemeKey.CONFIG_MODEL_ID) if show_model_id else Text()
            param_parts = _get_model_params_display(model)

        segments: list[Text] = [Text(role, style="yellow") for role in roles]
        segments.extend(part for part in param_parts if part.plain)
        selector_text = Text(selector, style="dim") if model.model_label else None
        model_rows.append(_ModelDisplayRow(alias=name, model_id=model_id, segments=segments, selector=selector_text))

    return model_rows


def display_models_and_providers(
    config: Config,
    *,
    show_all: bool = False,
    console: Console | None = None,
) -> None:
    """Display providers and models using a compact, responsive tree style."""
    if console is None:
        themes = get_theme(config.theme)
        console = Console(theme=themes.app_theme)

    sorted_providers = sorted(
        config.provider_list,
        key=lambda p: (p.disabled, p.is_api_key_missing(), p.provider_name),
    )
    if not show_all:
        sorted_providers = [p for p in sorted_providers if (not p.disabled) and (not p.is_api_key_missing())]

    printed_any_provider = False
    rows_by_provider = {
        provider.provider_name: _build_model_display_rows(provider, config, include_disabled=show_all)
        for provider in sorted_providers
    }

    for provider in sorted_providers:
        if printed_any_provider:
            console.print()
        printed_any_provider = True

        rows = rows_by_provider[provider.provider_name]
        console.print(_build_provider_header(provider, show_provider_id=any(row.selector is None for row in rows)))
        if not rows:
            continue

        arrow_alias_width = max((row.alias.cell_len for row in rows if row.model_id.plain), default=0)
        identities = [_format_row_identity(row, arrow_alias_width) for row in rows]
        identity_width = max((ident.cell_len for ident in identities), default=0)

        inline_indent = 2 + identity_width + 2
        inline_avail = console.width - inline_indent
        use_inline = inline_avail >= _MIN_INLINE_ANNOTATION_WIDTH
        annotation_width = inline_avail if use_inline else console.width - _STACKED_CONTINUATION_INDENT
        stacked_prefix = " " * _STACKED_CONTINUATION_INDENT

        for row, ident in zip(rows, identities, strict=True):
            selector = row.selector
            if selector is not None and selector.cell_len <= annotation_width:
                wrapped = _wrap_segments([*row.segments, selector], annotation_width)
                selector = None
            else:
                wrapped = _wrap_segments(row.segments, max(20, annotation_width))

            if use_inline and wrapped:
                first = Text("  ")
                first.append_text(_pad_text_right(ident, identity_width))
                first.append("  ")
                first.append_text(wrapped[0])
                console.print(first)
                cont_prefix = " " * inline_indent
                for extra in wrapped[1:]:
                    console.print(Text.assemble(cont_prefix, extra))
            else:
                console.print(Text.assemble("  ", ident))
                for extra in wrapped:
                    console.print(Text.assemble(stacked_prefix, extra))

            if selector is not None:
                console.print(Text.assemble(stacked_prefix, selector), soft_wrap=True)


def build_model_inventory(config: Config, *, show_all: bool = False) -> list[dict[str, Any]]:
    providers = {provider.provider_name: provider for provider in config.provider_list}
    return [
        {
            "selector": entry.selector,
            "model_name": entry.model_name,
            "provider": entry.provider,
            "model_id": entry.model_id,
            "available": not (
                entry.disabled or providers[entry.provider].disabled or providers[entry.provider].is_api_key_missing()
            ),
            "disabled": entry.disabled or providers[entry.provider].disabled,
            "parameters": entry.model_dump(
                mode="json",
                include={
                    "thinking",
                    "effort",
                    "supported_efforts",
                    "verbosity",
                    "fast_mode",
                    "service_tier",
                    "speeds",
                    "cache_retention",
                    "supports_vision",
                    "provider_routing",
                },
                exclude_none=True,
            ),
        }
        for entry in config.iter_model_entries(only_available=not show_all, include_disabled=show_all)
    ]


def build_json_inventory(config: Config, *, show_all: bool = False) -> dict[str, Any]:
    from klaude_code.config.config import format_model_preference

    return {
        "models": build_model_inventory(config, show_all=show_all),
        "defaults": {
            "main_model": format_model_preference(config.main_model),
            "fast_model": format_model_preference(config.fast_model),
            "compact_model": format_model_preference(config.compact_model),
        },
    }


def models_command(
    json_: bool = typer.Option(False, "--json", help="Machine-readable models, parameters, and defaults"),
    show_all: bool = typer.Option(False, "--all", help="Include disabled models and unavailable providers"),
) -> None:
    """List configured models by provider, with parameters and agent-role bindings.

    Select a model with `klaude -m SELECTOR` or `klaude run --model SELECTOR`.
    This command reads local configuration only; it does not create a Runtime.
    """
    from klaude_code.config import ConfigValidationError, load_config

    try:
        config = load_config()
    except ConfigValidationError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(1) from None

    if json_:
        typer.echo(json.dumps(build_json_inventory(config, show_all=show_all), ensure_ascii=False, indent=2))
        return

    from klaude_code.tui.terminal.color import is_light_terminal_background

    if config.theme is None and sys.stdout.isatty():
        detected = is_light_terminal_background()
        if detected is not None:
            config.theme = "light" if detected else "dark"
    if not config.iter_model_entries(only_available=not show_all, include_disabled=show_all):
        typer.echo("no models available; use `klaude models --all` to inspect configured models")
        return
    display_models_and_providers(config, show_all=show_all)


def register_models_command(app: typer.Typer) -> None:
    app.command("models")(models_command)
