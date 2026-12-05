import os
from dataclasses import dataclass

from rich.console import Console
from rich.text import Text

from klaude_code.auth.env import get_auth_env
from klaude_code.config import Config
from klaude_code.config.config import ModelConfig, ModelPreference, ProviderConfig, parse_env_var_syntax
from klaude_code.config.sub_agent_model import SubAgentModelResolver
from klaude_code.protocol.llm_param import LLMClientProtocol
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme


def mask_api_key(api_key: str | None) -> str:
    """Mask API key to show only first 6 and last 6 characters with *** in between"""
    if not api_key:
        return ""

    if len(api_key) <= 12:
        return api_key

    return f"{api_key[:6]}…{api_key[-6:]}"


def _resolve_env_var_source(env_var_expression: str) -> str | None:
    """Return 'env' if the value comes from os.environ, 'configured' if from auth store."""
    for env_var_name in env_var_expression.split("|"):
        if os.environ.get(env_var_name):
            return "env"
        if get_auth_env(env_var_name):
            return "configured"
    return None


def _format_secret_value_display(value: str | None, *, fallback_name: str) -> Text:
    """Format `${ENV}` or raw secret as `NAME=masked`.

    For `${A|B}` syntax, keep the expression as-is to show fallback order.
    """
    env_var, resolved = parse_env_var_syntax(value)

    if env_var:
        if resolved:
            source = _resolve_env_var_source(env_var)
            source_label = " (env)" if source == "env" else " (configured)" if source == "configured" else ""
            return Text.assemble(
                (f"{env_var}=", "dim"),
                (mask_api_key(resolved), ThemeKey.CONFIG_PARAM_VALUE),
                (source_label, "dim"),
            )
        return Text.assemble((f"{env_var}=", "dim"), ("(not set)", ThemeKey.CONFIG_STATUS_ERROR))
    if value:
        return Text.assemble((f"{fallback_name}=", "dim"), (mask_api_key(value), ThemeKey.CONFIG_PARAM_VALUE))
    return Text("")


def _format_aws_credentials_display(provider: ProviderConfig) -> list[Text]:
    """Format AWS Bedrock credentials display for provider header."""
    parts: list[Text] = []
    for field, label in (
        (provider.aws_access_key, "AWS_BEDROCK_ACCESS_KEY_ID"),
        (provider.aws_secret_key, "AWS_BEDROCK_SECRET_ACCESS_KEY"),
        (provider.aws_region, "AWS_BEDROCK_REGION"),
    ):
        display = _format_secret_value_display(field, fallback_name=label)
        if display.plain:
            parts.append(display)
    return parts


def _build_provider_header(
    provider: ProviderConfig, *, show_credentials: bool = True, show_provider_id: bool = False
) -> Text:
    """Build single-line provider summary shown above the model tree."""
    provider_available = (not provider.disabled) and (not provider.is_api_key_missing())

    header = Text()
    provider_label = provider.provider_label or provider.provider_name
    header.append(provider_label, style=ThemeKey.CONFIG_PROVIDER)

    details: list[Text] = []
    if show_provider_id and provider_label != provider.provider_name:
        details.append(Text(provider.provider_name, style="dim"))
    if not show_credentials:
        details.append(Text(provider.protocol.value, style="dim"))
    elif provider.protocol == LLMClientProtocol.CHATGPT_OAUTH:
        details.append(Text("auth", style=ThemeKey.CONFIG_PARAM_LABEL))
    elif provider.protocol == LLMClientProtocol.BEDROCK:
        details.extend(_format_aws_credentials_display(provider))
    else:
        api_key_display = _format_secret_value_display(provider.api_key, fallback_name="API_KEY")
        if api_key_display.plain:
            details.append(api_key_display)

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
    speed tiers (``speed fast``), and omits verbose protocol noise
    (``summary``, ``verbosity``, ``adaptive thinking``, ``provider routing``).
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


_MIN_INLINE_ANNOTATION_WIDTH = 32
_STACKED_CONTINUATION_INDENT = 4


@dataclass(frozen=True, slots=True)
class _ModelDisplayRow:
    alias: Text
    model_id: Text
    segments: list[Text]
    selector: Text | None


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
        """Resolve a preference to the selector whose row carries its role tags.

        Available models win: a model that only an unusable provider defines would
        otherwise put the tags on a row `show_all=False` never prints.
        """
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

    # Build reverse mapping: model_name -> list of agent roles using it
    model_to_agents: dict[str, list[str]] = {}
    for agent_role, model_name in (config.sub_agent_models or {}).items():
        selector = _resolve_model_preference(model_name)
        if selector is None:
            continue
        if selector not in model_to_agents:
            model_to_agents[selector] = []
        model_to_agents[selector].append(agent_role)

    # Roles whose configured chain has no available model run on the main model
    # instead, so tag them where they actually land rather than dropping them.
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
            # Build role tags for this model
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


def _build_model_rows(
    provider: ProviderConfig,
    config: Config,
    *,
    include_disabled: bool = True,
) -> list[tuple[Text, Text, Text]]:
    """Build (alias, model id, annotations) cells per model under a provider."""
    return [
        (
            row.alias,
            row.model_id,
            Text(" · ", style="dim").join([*row.segments, row.selector] if row.selector is not None else row.segments),
        )
        for row in _build_model_display_rows(provider, config, include_disabled=include_disabled)
    ]


def display_models_and_providers(
    config: Config,
    *,
    show_all: bool = False,
    show_credentials: bool = True,
    console: Console | None = None,
) -> None:
    """Display providers and models using a compact, responsive tree style."""
    if console is None:
        themes = get_theme(config.theme)
        console = Console(theme=themes.app_theme)

    # Sort providers: enabled+available first, disabled/unavailable last
    sorted_providers = sorted(
        config.provider_list,
        key=lambda p: (p.disabled, p.is_api_key_missing(), p.provider_name),
    )

    # Filter out disabled/unavailable providers unless show_all is True
    if not show_all:
        sorted_providers = [p for p in sorted_providers if (not p.disabled) and (not p.is_api_key_missing())]

    printed_any_provider = False
    rows_by_provider = {
        provider.provider_name: _build_model_display_rows(provider, config, include_disabled=show_all)
        for provider in sorted_providers
    }

    def _print_provider(provider: ProviderConfig) -> None:
        nonlocal printed_any_provider
        if printed_any_provider:
            console.print()
        printed_any_provider = True

        rows = rows_by_provider[provider.provider_name]
        console.print(
            _build_provider_header(
                provider, show_credentials=show_credentials, show_provider_id=any(row.selector is None for row in rows)
            )
        )
        if not rows:
            return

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

    for provider in sorted_providers:
        _print_provider(provider)
