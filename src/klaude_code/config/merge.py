"""Config merge logic: combine builtin and user configurations."""

from __future__ import annotations

from typing import TYPE_CHECKING

from klaude_code.config.config import (
    Config,
    ModelConfig,
    ProviderConfig,
    UserProviderConfig,
    WebSearchConfig,
    WebSearchProviderConfig,
    config_path,
    normalize_provider_name,
)
from klaude_code.log import log

if TYPE_CHECKING:
    from klaude_code.config.config import UserConfig


def _merge_model(builtin: ModelConfig, user: ModelConfig) -> ModelConfig:
    """Merge user model config with builtin model config.

    Strategy: user values take precedence if explicitly set (not unset).
    This allows users to override specific fields (e.g., disabled=true/false)
    without losing other builtin settings (e.g., model_id, max_tokens).
    ``speeds`` maps are merged per speed name so adding a new speed tier
    (e.g. ``ultra``) keeps existing builtin speeds (e.g. ``fast``).
    The builtin label describes its original model ID.
    """
    merged_data = builtin.model_dump()
    user_data = user.model_dump(exclude_unset=True, exclude={"model_name"})
    for key, value in user_data.items():
        if value is None:
            continue
        if key == "speeds" and isinstance(value, dict) and isinstance(merged_data.get("speeds"), dict):
            merged_data["speeds"] = {**merged_data["speeds"], **value}
        else:
            merged_data[key] = value
    if merged_data["model_id"] != builtin.model_id and user_data.get("model_label") is None:
        merged_data["model_label"] = None
    return ModelConfig.model_validate(merged_data)


def _merge_provider(builtin: ProviderConfig, user: UserProviderConfig) -> ProviderConfig:
    """Merge user provider config with builtin provider config.

    Strategy:
    - model_list: merge by model_name, user model fields override builtin fields
    - Other fields (api_key, base_url, etc.): user config takes precedence if set
    """
    # Merge model_list: builtin first, then user overrides/appends
    merged_models: dict[str, ModelConfig] = {}
    for m in builtin.model_list:
        merged_models[m.model_name] = m
    for m in user.model_list:
        if m.model_name in merged_models:
            # Merge with builtin model
            merged_models[m.model_name] = _merge_model(merged_models[m.model_name], m)
        elif not m.model_id:
            log(
                (
                    f"Warning: skipped model '{m.model_name}@{builtin.provider_name}' in {config_path}: "
                    "not a builtin model and 'model_id' is not set. Remove the entry or add 'model_id'.",
                    "yellow",
                )
            )
        else:
            # New model from user
            merged_models[m.model_name] = m

    # For other fields, use user values if explicitly set, otherwise use builtin.
    merged_data = builtin.model_dump()
    user_data = user.model_dump(exclude_unset=True, exclude={"model_list"})

    # Update with user's explicit settings
    for key, value in user_data.items():
        if value is not None:
            merged_data[key] = value

    merged_data["model_list"] = [m.model_dump() for m in merged_models.values()]
    return ProviderConfig.model_validate(merged_data)


def _merge_web_search(user: WebSearchConfig | None, builtin: WebSearchConfig) -> WebSearchConfig:
    """Merge user web_search config with builtin defaults.

    Strategy: the user's ``providers`` list replaces the builtin list (its
    membership AND order define the chain), but each entry's unset fields
    (api_key/base_url/model) inherit from the builtin entry of the same name,
    so reordering only requires listing provider names.

    A ``web_search: {}`` section (``providers`` never set) is not an override:
    it inherits the builtin chain. Only an explicit ``providers: []`` disables
    web search.
    """
    if user is None or "providers" not in user.model_fields_set:
        return builtin.model_copy(deep=True)
    builtin_by_name = {p.provider: p for p in builtin.providers}
    merged_providers: list[WebSearchProviderConfig] = []
    for entry in user.providers:
        base = builtin_by_name.get(entry.provider)
        if base is None:
            merged_providers.append(entry)
            continue
        merged_providers.append(
            WebSearchProviderConfig(
                provider=entry.provider,
                api_key=entry.api_key if entry.api_key is not None else base.api_key,
                base_url=entry.base_url if entry.base_url is not None else base.base_url,
                model=entry.model if entry.model is not None else base.model,
            )
        )
    return WebSearchConfig(providers=merged_providers)


def merge_configs(user_config: UserConfig | None, builtin_config: Config) -> Config:
    """Merge user config with builtin config.

    Strategy:
    - provider_list: merge by provider_name
      - Same name: merge model_list (user models override/append), other fields user takes precedence
      - New name: add to list
    - main_model: user config takes precedence
    - sub_agent_models: merge, user takes precedence
    - theme: user config takes precedence

    The returned Config keeps a reference to user_config for saving.
    """
    if user_config is None:
        # No user config - still re-validate so local ProviderConfig behavior is applied.
        revalidated_providers = [ProviderConfig.model_validate(p.model_dump()) for p in builtin_config.provider_list]
        merged = Config(
            main_model=builtin_config.main_model,
            fast_model=builtin_config.fast_model,
            compact_model=builtin_config.compact_model,
            sub_agent_models=dict(builtin_config.sub_agent_models),
            sub_agent_model_decision_tree=builtin_config.sub_agent_model_decision_tree,
            theme=builtin_config.theme,
            cache_warming=builtin_config.cache_warming,
            web_search=_merge_web_search(None, builtin_config.web_search),
            provider_list=revalidated_providers,
        )
        merged.set_user_config(None)
        return merged

    # Build lookup for builtin providers
    builtin_providers: dict[str, ProviderConfig] = {
        normalize_provider_name(p.provider_name): p for p in builtin_config.provider_list
    }

    # Merge provider_list: user providers come first (higher priority in model resolution),
    # followed by builtin-only providers.
    merged_providers: dict[str, ProviderConfig] = {}
    for user_provider in user_config.provider_list:
        provider_name = normalize_provider_name(user_provider.provider_name)
        if provider_name in builtin_providers:
            # Merge with builtin provider; place merged entry first (user priority)
            merged_providers[provider_name] = _merge_provider(builtin_providers[provider_name], user_provider)
        else:
            # Unknown provider without a protocol: a stale override of a removed
            # builtin, or an incomplete custom provider. Warn and skip instead of
            # aborting startup.
            if user_provider.protocol is None:
                log(
                    (
                        f"Warning: skipped provider '{provider_name}' in {config_path}: "
                        "not a builtin provider and 'protocol' is not set. Remove the entry or add 'protocol'.",
                        "yellow",
                    )
                )
                continue
            merged_providers[provider_name] = ProviderConfig.model_validate(user_provider.model_dump())
    # Append builtin providers not referenced by user config
    for name, provider in builtin_providers.items():
        if name not in merged_providers:
            merged_providers[name] = provider

    # Merge sub_agent_models
    merged_sub_agent_models = {**builtin_config.sub_agent_models, **user_config.sub_agent_models}

    # Re-validate providers to ensure compatibility (tests may monkeypatch the class)
    revalidated_providers = [ProviderConfig.model_validate(p.model_dump()) for p in merged_providers.values()]
    merged = Config(
        main_model=user_config.main_model or builtin_config.main_model,
        model_efforts=user_config.model_efforts,
        fast_model=user_config.fast_model or builtin_config.fast_model,
        compact_model=user_config.compact_model or builtin_config.compact_model,
        sub_agent_models=merged_sub_agent_models,
        sub_agent_model_decision_tree=user_config.sub_agent_model_decision_tree
        or builtin_config.sub_agent_model_decision_tree,
        theme=user_config.theme or builtin_config.theme,
        cache_warming=user_config.cache_warming or builtin_config.cache_warming,
        web_search=_merge_web_search(user_config.web_search, builtin_config.web_search),
        provider_list=revalidated_providers,
    )
    # Keep reference to user config for saving
    merged.set_user_config(user_config)
    return merged
