import asyncio
import contextlib
import difflib
import os
import re
import stat
from dataclasses import dataclass
from dataclasses import field as dc_field
from enum import Enum
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from klaude_code.auth.env import get_auth_env
from klaude_code.config.builtin_config import get_builtin_config
from klaude_code.protocol import llm_param
from klaude_code.protocol.model_catalog import ModelCatalogEntry
from klaude_code.protocol.models.cache_warming import CacheWarmingMode
from klaude_code.protocol.sub_agent import iter_sub_agent_profiles

type ModelPreference = str | list[str] | None

# Pattern to match ${ENV_VAR} and ${PRIMARY|FALLBACK} syntax
_ENV_VAR_PATTERN = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*(?:\|[A-Za-z_][A-Za-z0-9_]*)*)\}$")
# Unanchored variant for extracting every ${...} reference from a value.
_ENV_REF_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*(?:\|[A-Za-z_][A-Za-z0-9_]*)*)\}")
_REMOVED_PROVIDER_NAMES = {"copilot", "github-copilot"}


class RemovedProviderError(ValueError):
    """Raised when config references a provider that has been removed."""


def normalize_provider_name(provider_name: str) -> str:
    if provider_name.casefold() in _REMOVED_PROVIDER_NAMES:
        raise RemovedProviderError(
            "GitHub Copilot provider support has been removed. "
            "Remove 'copilot' and 'github-copilot' from your klaude config."
        )
    return provider_name


_SUGGESTION_MIN_SCORE = 0.4
_PROVIDER_MATCH_BONUS = 0.3


def _normalize_model_key(value: str) -> str:
    """Casefold and strip non-alphanumerics for loose model name comparison."""

    return "".join(ch for ch in value.casefold() if ch.isalnum())


class ModelAvailability(str, Enum):
    AVAILABLE = "available"
    UNKNOWN = "unknown"
    INVALID_SELECTOR = "invalid_selector"
    NO_MATCHING_PROVIDER = "no_matching_provider"
    PROVIDER_DISABLED = "provider_disabled"
    MISSING_CREDENTIALS = "missing_credentials"
    MODEL_DISABLED = "model_disabled"


@dataclass(frozen=True)
class ModelDiagnosis:
    """Result of diagnosing whether a model selector is usable."""

    availability: ModelAvailability
    detail: str
    suggestions: list[str] = dc_field(default_factory=list[str])

    @property
    def is_available(self) -> bool:
        return self.availability == ModelAvailability.AVAILABLE


@dataclass(frozen=True)
class ModelConfigCandidate:
    """Resolved model selector with its concrete provider config."""

    selector: str
    model_name: str
    provider: str
    llm_config: llm_param.LLMConfigParameter
    base_model_name: str | None = None
    default_effort: str | None = None
    model_label: str | None = None
    provider_label: str | None = None


def parse_env_var_syntax(value: str | None) -> tuple[str | None, str | None]:
    """Parse a value that may use ${ENV_VAR} syntax.

    Returns:
        A tuple of (env_var_expression, resolved_value).
        - If value uses ${ENV_VAR} or ${A|B} syntax:
          (env_var_expression, resolved_value)
          Priority for each env var: os.environ > klaude-auth.json env section
          For ${A|B}, A is tried first, then B.
        - If value is a plain string: (None, value)
        - If value is None: (None, None)
    """
    if value is None:
        return None, None

    match = _ENV_VAR_PATTERN.match(value)
    if match:
        env_var_expression = match.group(1)
        env_var_names = env_var_expression.split("|")
        resolved = None
        for env_var_name in env_var_names:
            # Priority: real env var > auth.json env section
            resolved = os.environ.get(env_var_name) or get_auth_env(env_var_name)
            if resolved is not None:
                break
        return env_var_expression, resolved

    return None, value


def resolve_api_key(value: str | None) -> str | None:
    """Resolve an API key value, expanding ${ENV_VAR} syntax if present."""
    _, resolved = parse_env_var_syntax(value)
    return resolved


def _normalize_model_preference(value: Any) -> ModelPreference:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip()
        return normalized or None
    if isinstance(value, list):
        normalized_list: list[str] = []
        for item in cast(list[object], value):
            s = str(item).strip()
            if s:
                normalized_list.append(s)
        return normalized_list or None
    return value


def _normalize_provider_name_in_payload(data: Any) -> Any:
    """Normalize ``provider_name`` alias in a model-validator payload (before mode)."""
    if not isinstance(data, dict):
        return data
    payload = cast(dict[str, Any], data)
    provider_name = payload.get("provider_name")
    if isinstance(provider_name, str):
        payload["provider_name"] = normalize_provider_name(provider_name)
    return payload


def _normalize_sub_agent_models_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Normalize model preferences and sub_agent_models in a validator payload (before mode)."""
    data["main_model"] = _normalize_model_preference(data.get("main_model"))
    data["fast_model"] = _normalize_model_preference(data.get("fast_model"))
    data["compact_model"] = _normalize_model_preference(data.get("compact_model"))
    raw_val: Any = data.get("sub_agent_models") or {}
    raw_models: dict[str, Any] = cast(dict[str, Any], raw_val) if isinstance(raw_val, dict) else {}
    normalized: dict[str, ModelPreference] = {}
    key_map: dict[str, str] = {}
    for profile in iter_sub_agent_profiles():
        key_map[profile.name.lower()] = profile.name
    for key, value in dict(raw_models).items():
        normalized_key = str(key).strip().lower()
        canonical = key_map.get(normalized_key)
        if canonical is None:
            continue
        normalized_value = _normalize_model_preference(value)
        if normalized_value is None:
            continue
        normalized[canonical] = normalized_value
    data["sub_agent_models"] = normalized
    return data


def _iter_model_preference_values(value: ModelPreference) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    return list(value)


def format_model_preference(value: ModelPreference) -> str | None:
    choices = _iter_model_preference_values(value)
    if not choices:
        return None
    return " > ".join(choices)


def prioritize_model_preference(current: ModelPreference, selected_model: str) -> ModelPreference:
    """Move or insert a selected model to the front of a preference chain."""

    selected = selected_model.strip()
    if not selected:
        return current
    if current is None:
        return selected
    if isinstance(current, str):
        return current if current == selected else [selected, current]

    remaining = [model for model in current if model != selected]
    return [selected, *remaining]


config_path = Path.home() / ".klaude" / "klaude-config.yaml"
example_config_path = Path.home() / ".klaude" / "klaude-config.example.yaml"


class ModelConfig(llm_param.LLMConfigModelParameter):
    """Model configuration that flattens LLMConfigModelParameter fields."""

    model_name: str = Field(default="", validate_default=True)
    model_label: str | None = None
    model_alias: list[str] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _default_model_name(cls, data: dict[str, Any]) -> dict[str, Any]:
        if not data.get("model_name") and data.get("model_id"):
            data["model_name"] = data["model_id"]
        return data

    @field_validator("model_name")
    @classmethod
    def _validate_model_name(cls, v: str) -> str:
        if not v:
            raise ValueError("model_name or model_id must be provided")
        return v

    @field_validator("model_alias", mode="before")
    @classmethod
    def _normalize_model_alias(cls, value: Any) -> Any:
        if value is None:
            return []
        if isinstance(value, list):
            return [alias for item in value if (alias := str(item).strip())]
        return value


class ProviderConfig(llm_param.LLMConfigProviderParameter):
    """Full provider configuration (used in merged config)."""

    provider_label: str | None = None
    disabled: bool = False
    model_list: list[ModelConfig] = Field(default_factory=lambda: [])

    @model_validator(mode="before")
    @classmethod
    def _normalize_provider_name_in_model(cls, data: Any) -> Any:
        return _normalize_provider_name_in_payload(data)

    def get_resolved_api_key(self) -> str | None:
        """Get the resolved API key, expanding ${ENV_VAR} syntax if present."""
        return resolve_api_key(self.api_key)

    def is_api_key_missing(self) -> bool:
        """Check if the API key is missing (either not set or env var not found).

        For OAuth protocols, checks OAuth login status instead of API key.
        For bedrock protocol, checks AWS credentials instead of API key.
        """
        from klaude_code.protocol.llm_param import LLMClientProtocol

        if self.protocol == LLMClientProtocol.CHATGPT_OAUTH:
            # ChatGPT uses OAuth authentication, not an API key
            from klaude_code.auth.chatgpt.token_manager import ChatGPTTokenManager

            token_manager = ChatGPTTokenManager()
            state = token_manager.get_state()
            # Consider available if logged in. Token refresh happens on-demand.
            return state is None

        if self.protocol == LLMClientProtocol.BEDROCK:
            # Bedrock uses AWS credentials, not API key. Region is always required.
            _, resolved_profile = parse_env_var_syntax(self.aws_profile)
            _, resolved_region = parse_env_var_syntax(self.aws_region)

            # When using profile, we still need region to initialize the client.
            if resolved_profile:
                return resolved_region is None

            _, resolved_access_key = parse_env_var_syntax(self.aws_access_key)
            _, resolved_secret_key = parse_env_var_syntax(self.aws_secret_key)
            return resolved_region is None or resolved_access_key is None or resolved_secret_key is None

        return self.get_resolved_api_key() is None


WebSearchProviderName = Literal["parallel", "exa", "brave", "deepseek", "openai"]


class WebSearchProviderConfig(BaseModel):
    """One web search provider entry; list order in ``WebSearchConfig`` is priority order."""

    provider: WebSearchProviderName
    # API key value; supports ${ENV_VAR} syntax (resolved via os.environ > klaude-auth.json).
    api_key: str | None = None
    # Endpoint base; used by DeepSeek Search and OpenAI Responses.
    base_url: str | None = None
    # Model ID; only used by OpenAI's LLM-backed search.
    model: str | None = None


class WebSearchConfig(BaseModel):
    """Web search provider chain. Providers are tried in list order."""

    providers: list[WebSearchProviderConfig] = Field(default_factory=lambda: [])


def default_web_search_config() -> WebSearchConfig:
    """Builtin web search defaults. Mirrors the ``web_search`` section of builtin_config.yaml."""
    return WebSearchConfig(
        providers=[
            WebSearchProviderConfig(provider="parallel", api_key="${PARALLEL_API_KEY}"),
            WebSearchProviderConfig(provider="exa", api_key="${EXA_API_KEY}"),
            WebSearchProviderConfig(provider="brave", api_key="${BRAVE_API_KEY}"),
            WebSearchProviderConfig(
                provider="deepseek",
                api_key="${DEEPSEEK_API_KEY}",
                base_url="https://api.deepseek.com",
            ),
            WebSearchProviderConfig(
                provider="openai",
                api_key="${OPENAI_API_KEY}",
                base_url="https://api.openai.com/v1",
                model="gpt-6-luna",
            ),
        ]
    )


class UserProviderConfig(BaseModel):
    """User provider configuration (allows partial overrides).

    Unlike ProviderConfig, protocol is optional here since user may only want
    to add models to an existing builtin provider.
    """

    provider_name: str
    provider_label: str | None = None
    protocol: llm_param.LLMClientProtocol | None = None
    disabled: bool = False
    base_url: str | None = None
    api_key: str | None = None
    aws_access_key: str | None = None
    aws_secret_key: str | None = None
    aws_region: str | None = None
    aws_session_token: str | None = None
    aws_profile: str | None = None
    model_list: list[ModelConfig] = Field(default_factory=lambda: [])

    @model_validator(mode="before")
    @classmethod
    def _normalize_provider_name_in_model(cls, data: Any) -> Any:
        return _normalize_provider_name_in_payload(data)


class ModelEntry(llm_param.LLMConfigModelParameter):
    """Model entry with provider info, flattens LLMConfigModelParameter fields."""

    model_name: str
    model_label: str | None = None
    model_alias: list[str] = Field(default_factory=list)
    provider: str
    provider_label: str | None = None

    @property
    def selector(self) -> str:
        """Return a provider-qualified model selector.

        This selector can be persisted in user config (e.g. ``sonnet@openrouter``)
        and later resolved via :meth:`Config.get_model_config`.
        """

        return f"{self.model_name}@{self.provider}"


def _find_model(provider: ProviderConfig, requested_model: str) -> ModelConfig | None:
    for model in provider.model_list:
        if model.model_name == requested_model:
            return model
    for model in provider.model_list:
        if requested_model in model.model_alias:
            return model
    return None


def _model_accepts_effort(model: ModelConfig, effort: llm_param.EffortLevel) -> bool:
    if model.supported_efforts:
        return True
    return model.effective_effort == effort


def _resolve_model_in_provider(
    provider: ProviderConfig,
    requested_model: str,
) -> tuple[ModelConfig, llm_param.EffortLevel | None, str | None] | None:
    """Resolve ``requested_model`` in ``provider``, supporting ``:effort`` and ``:speed`` suffixes.

    Exact matches against ``model_name`` / ``model_alias`` always win before
    stripping trailing modifiers, so custom or legacy entries containing colons
    keep resolving untouched.
    """
    exact = _find_model(provider, requested_model)
    if exact is not None:
        return exact, None, None

    if ":" not in requested_model:
        return None

    base1, mod1 = requested_model.rsplit(":", 1)
    if base1 and mod1:
        m1 = _find_model(provider, base1)
        if m1 is not None:
            if llm_param.is_valid_effort(mod1) and _model_accepts_effort(m1, mod1):
                return m1, mod1, None
            if mod1 in m1.speeds:
                return m1, None, mod1

        if ":" in base1:
            base2, mod2 = base1.rsplit(":", 1)
            if base2 and mod2:
                m2 = _find_model(provider, base2)
                if m2 is not None:
                    if llm_param.is_valid_effort(mod2) and _model_accepts_effort(m2, mod2) and mod1 in m2.speeds:
                        return m2, mod2, mod1
                    if llm_param.is_valid_effort(mod1) and _model_accepts_effort(m2, mod1) and mod2 in m2.speeds:
                        return m2, mod1, mod2

    return None


def _canonical_resolved_model_name(
    model: ModelConfig,
    *,
    effort: llm_param.EffortLevel | None,
    speed: str | None,
) -> str:
    effective_effort: str | None = None
    if effort is not None:
        effective_effort = (
            llm_param.clamp_effort(model.supported_efforts, effort) if model.supported_efforts else effort
        )
    return llm_param.format_model_selector(
        model.model_name,
        effort=effective_effort,
        default_effort=model.effective_effort,
        speed=speed,
    )


def _model_similarity_names(model: ModelEntry) -> list[str]:
    return [model.model_name, *model.model_alias]


def _normalize_cache_warming(value: object) -> CacheWarmingMode:
    match value:
        case "off" | False:
            return "off"
        case "always":
            return "always"
        case _:
            return "streaming"


class UserConfig(BaseModel):
    """User configuration (what gets saved to disk)."""

    main_model: ModelPreference = None
    model_efforts: dict[str, llm_param.EffortLevel] = Field(default_factory=dict)
    fast_model: ModelPreference = None
    compact_model: ModelPreference = None
    sub_agent_models: dict[str, ModelPreference] = Field(default_factory=dict)
    sub_agent_model_decision_tree: str | None = None
    theme: str | None = None
    cache_warming: CacheWarmingMode | None = None
    # Max concurrently running headless sessions (spawned via `klaude run`).
    # Web search provider chain override; None means "use builtin defaults".
    web_search: WebSearchConfig | None = None
    provider_list: list[UserProviderConfig] = Field(default_factory=lambda: [])

    _validate_cache_warming = field_validator("cache_warming", mode="before")(_normalize_cache_warming)

    @model_validator(mode="before")
    @classmethod
    def _normalize_sub_agent_models(cls, data: dict[str, Any]) -> dict[str, Any]:
        return _normalize_sub_agent_models_payload(data)


_MERGEABLE_USER_FIELDS = (
    "main_model",
    "fast_model",
    "compact_model",
    "sub_agent_model_decision_tree",
    "theme",
    "cache_warming",
    "web_search",
)


def _read_user_config_for_merge() -> UserConfig | None:
    """Read the on-disk user config for a merging save.

    Returns an empty config when the file is absent, and None when it cannot be
    parsed (the caller then falls back to a full overwrite).
    """
    from klaude_code.config.loader import load_user_config_from_disk

    try:
        return load_user_config_from_disk() or UserConfig()
    except (OSError, ValueError):
        return None


def _apply_user_config_changes(target: UserConfig, *, baseline: UserConfig, current: UserConfig) -> None:
    """Apply the ``baseline`` -> ``current`` diff onto ``target`` in place.

    Two rules, in order:

    1. A value this process changed (differs from ``baseline``) overwrites
       ``target``. The process asked for it, so it wins.
    2. A value ``target`` does not hold at all keeps ``current``'s. ``target``
       comes from the file, so an empty slot usually means the file never had it
       -- writing ``current`` restores it instead of dropping it. The trade-off:
       a value another process deliberately removed comes back.

    Everything else keeps ``target``'s value, so a writer never rolls back a
    field it did not touch. Providers merge per ``provider_name``: two processes
    editing the same provider still race, and the last writer wins for it.
    """
    for name in _MERGEABLE_USER_FIELDS:
        value = getattr(current, name)
        if value != getattr(baseline, name) or (value is not None and getattr(target, name) is None):
            setattr(target, name, value)

    for key, effort in current.model_efforts.items():
        if effort != baseline.model_efforts.get(key):
            target.model_efforts[key] = effort
    for key in baseline.model_efforts.keys() - current.model_efforts.keys():
        if target.model_efforts.get(key) == baseline.model_efforts[key]:
            del target.model_efforts[key]

    for key in set(current.sub_agent_models) | set(baseline.sub_agent_models):
        value = current.sub_agent_models.get(key)
        previous = baseline.sub_agent_models.get(key)
        if value == previous:
            if value is not None and key not in target.sub_agent_models:
                target.sub_agent_models[key] = value
            continue
        if value is None:
            # A dropped key can also mean "same as builtin, so omit it" rather
            # than "clear it", so only delete while nobody else has changed it.
            if target.sub_agent_models.get(key) == previous:
                target.sub_agent_models.pop(key, None)
        else:
            target.sub_agent_models[key] = value

    baseline_providers = {item.provider_name: item for item in baseline.provider_list}
    current_providers = {item.provider_name: item for item in current.provider_list}

    removed = set(baseline_providers) - set(current_providers)
    if removed:
        target.provider_list = [item for item in target.provider_list if item.provider_name not in removed]

    target_index = {item.provider_name: index for index, item in enumerate(target.provider_list)}
    for provider_name, provider in current_providers.items():
        index = target_index.get(provider_name)
        if index is None:
            target.provider_list.append(provider)
            continue
        if provider != baseline_providers.get(provider_name):
            target.provider_list[index] = provider


class Config(BaseModel):
    """Merged configuration (builtin + user) for runtime use."""

    main_model: ModelPreference = None
    # Picker presets keyed by base selector; they do not change model resolution.
    model_efforts: dict[str, llm_param.EffortLevel] = Field(default_factory=dict)
    fast_model: ModelPreference = None
    compact_model: ModelPreference = None
    sub_agent_models: dict[str, ModelPreference] = Field(default_factory=dict)
    sub_agent_model_decision_tree: str | None = None
    theme: str | None = None
    cache_warming: CacheWarmingMode = "streaming"
    # Web search provider chain (merged builtin defaults + user override).
    web_search: WebSearchConfig = Field(default_factory=default_web_search_config)
    provider_list: list[ProviderConfig] = Field(default_factory=lambda: [])

    # Internal: reference to original user config for saving
    _user_config: UserConfig | None = None
    # Internal: untouched copy of _user_config as it was loaded, so save() can
    # tell which user-level fields this process actually changed.
    _user_config_baseline: UserConfig | None = None
    # Internal: lazily built case-insensitive provider index (casefold name -> providers)
    _provider_index: dict[str, list[ProviderConfig]] | None = None

    _validate_cache_warming = field_validator("cache_warming", mode="before")(_normalize_cache_warming)

    @model_validator(mode="before")
    @classmethod
    def _normalize_sub_agent_models(cls, data: dict[str, Any]) -> dict[str, Any]:
        return _normalize_sub_agent_models_payload(data)

    def set_user_config(self, user_config: UserConfig | None) -> None:
        """Set the user config reference for saving."""
        object.__setattr__(self, "_user_config", user_config)
        baseline = user_config.model_copy(deep=True) if user_config is not None else None
        object.__setattr__(self, "_user_config_baseline", baseline)

    def set_provider_disabled(self, provider_name: str, disabled: bool) -> None:
        """Set a provider's disabled state and persist it as a user override."""
        provider = next((item for item in self.provider_list if item.provider_name == provider_name), None)
        if provider is None:
            matches = [item for item in self.provider_list if item.provider_name.casefold() == provider_name.casefold()]
            provider = matches[0] if len(matches) == 1 else None
        if provider is None:
            raise ValueError(f"Unknown provider: {provider_name}")

        provider.disabled = disabled

        user_config = self._user_config
        if user_config is None:
            user_config = UserConfig()
            self.set_user_config(user_config)

        user_provider = next(
            (item for item in user_config.provider_list if item.provider_name == provider.provider_name),
            None,
        )
        if user_provider is None:
            user_config.provider_list.append(
                UserProviderConfig(provider_name=provider.provider_name, disabled=disabled)
            )
        else:
            user_provider.disabled = disabled

    def get_candidate_disabled_reason(self, *, provider_name: str, model_name: str) -> str | None:
        """Return why a resolved candidate is disabled, or None if usable.

        Live LLM clients snapshot their provider config at build time; this is
        the call-time check that lets a disable toggle reach sessions that are
        already running. Only explicit disable flags count: a provider or model
        that no longer exists in the config keeps running on its snapshot.
        """
        reason: str | None = None
        for provider in self._providers_for(provider_name):
            if provider.disabled:
                reason = f"provider '{provider.provider_name}' is disabled"
                continue
            resolved = _resolve_model_in_provider(provider, model_name)
            model = resolved[0] if resolved is not None else None
            if model is not None and model.disabled:
                reason = f"model '{model_name}' is disabled in provider '{provider.provider_name}'"
                continue
            return None
        return reason

    def _get_provider_index(self) -> dict[str, list[ProviderConfig]]:
        """Return a cached case-insensitive index: casefold(provider_name) -> providers.

        Providers preserve ``provider_list`` order; an entry may hold multiple
        providers if names collide under casefold. Built lazily on first use.
        """
        index = self._provider_index
        if index is None:
            index = {}
            for provider in self.provider_list:
                index.setdefault(provider.provider_name.casefold(), []).append(provider)
            object.__setattr__(self, "_provider_index", index)
        return index

    def _providers_for(self, requested_provider: str | None) -> list[ProviderConfig]:
        """Resolve providers to scan for a (possibly None) requested provider.

        Returns all providers in order when unqualified, or only the providers
        matching ``requested_provider`` (case-insensitively) when qualified.
        """
        if requested_provider is None:
            return self.provider_list
        return self._get_provider_index().get(requested_provider.casefold(), [])

    def get_first_available_model(self, model_preference: ModelPreference) -> str | None:
        """Resolve a string-or-list model preference to the first available selector."""
        last_error: ValueError | None = None
        for model_name in _iter_model_preference_values(model_preference):
            try:
                _ = self.get_model_config(model_name)
                return model_name
            except RemovedProviderError:
                raise
            except ValueError as exc:
                last_error = exc
        if last_error is not None:
            raise last_error
        return None

    @classmethod
    def _split_model_selector(cls, model_selector: str) -> tuple[str, str | None]:
        """Split a model selector into (model_name, provider_name).

        Supported forms:
        - ``sonnet``: unqualified; caller should pick the first matching provider.
        - ``sonnet@openrouter``: provider-qualified.

        Note: the provider segment is checked for removed providers.
        """

        trimmed = model_selector.strip()
        if "@" not in trimmed:
            return trimmed, None

        base, provider = trimmed.rsplit("@", 1)
        base = base.strip()
        provider = normalize_provider_name(provider.strip())
        if not base or not provider:
            raise ValueError(f"Invalid model selector: {model_selector!r}")
        return base, provider

    def diagnose_model(self, model_selector: str, *, max_suggestions: int = 3) -> ModelDiagnosis:
        """Diagnose whether a selector is available and suggest close alternatives.

        Mirrors :meth:`get_model_config`'s acceptance logic, but returns a
        structured reason and a ranked list of similar available selectors
        instead of raising. Intended for startup validation and TUI hints.
        """

        try:
            requested_model, requested_provider = self._split_model_selector(model_selector)
        except ValueError as exc:
            return ModelDiagnosis(
                availability=ModelAvailability.INVALID_SELECTOR,
                detail=str(exc),
                suggestions=self._suggest_models(model_selector, None, max_suggestions=max_suggestions),
            )

        # Track the most informative failure observed across providers. If any
        # path yields AVAILABLE we return immediately; otherwise we surface the
        # recorded failure plus suggestions.
        best_failure: ModelDiagnosis | None = None
        provider_matched = False

        for provider in self._providers_for(requested_provider):
            provider_matched = True
            resolved = _resolve_model_in_provider(provider, requested_model)
            model = resolved[0] if resolved is not None else None
            model_present = model is not None

            if provider.disabled:
                if model_present:
                    best_failure = ModelDiagnosis(
                        availability=ModelAvailability.PROVIDER_DISABLED,
                        detail=f"Provider '{provider.provider_name}' is disabled",
                    )
                continue

            if provider.is_api_key_missing():
                if model_present:
                    best_failure = ModelDiagnosis(
                        availability=ModelAvailability.MISSING_CREDENTIALS,
                        detail=f"Provider '{provider.provider_name}' is missing credentials",
                    )
                continue

            if model is None:
                continue
            if model.disabled:
                best_failure = ModelDiagnosis(
                    availability=ModelAvailability.MODEL_DISABLED,
                    detail=f"Model '{requested_model}' is disabled in provider '{provider.provider_name}'",
                )
                continue
            return ModelDiagnosis(availability=ModelAvailability.AVAILABLE, detail="")

        suggestions = self._suggest_models(requested_model, requested_provider, max_suggestions=max_suggestions)

        if best_failure is not None:
            return ModelDiagnosis(
                availability=best_failure.availability,
                detail=best_failure.detail,
                suggestions=suggestions,
            )

        if requested_provider is not None and not provider_matched:
            return ModelDiagnosis(
                availability=ModelAvailability.NO_MATCHING_PROVIDER,
                detail=f"Provider '{requested_provider}' is not configured",
                suggestions=suggestions,
            )

        return ModelDiagnosis(
            availability=ModelAvailability.UNKNOWN,
            detail=f"Unknown model: {model_selector}",
            suggestions=suggestions,
        )

    def _suggest_models(
        self,
        requested_model: str,
        requested_provider: str | None,
        *,
        max_suggestions: int = 3,
    ) -> list[str]:
        """Return top-N available selectors ranked by model-name similarity.

        Candidates from the same provider as ``requested_provider`` receive a
        bonus so version drifts like ``gpt-5.2@openai`` -> ``gpt-5.4@openai``
        are preferred over same-name matches under a different provider.
        """

        candidates = self.iter_model_entries(only_available=True, include_disabled=False)
        if not candidates:
            return []

        requested_norm = _normalize_model_key(requested_model)
        requested_provider_cf = requested_provider.casefold() if requested_provider else None

        scored: list[tuple[float, str]] = []
        for cand in candidates:
            score = max(
                max(
                    difflib.SequenceMatcher(None, requested_model, name).ratio(),
                    difflib.SequenceMatcher(None, requested_norm, _normalize_model_key(name)).ratio(),
                )
                for name in _model_similarity_names(cand)
            )
            if requested_provider_cf and cand.provider.casefold() == requested_provider_cf:
                score += _PROVIDER_MATCH_BONUS
            if score >= _SUGGESTION_MIN_SCORE:
                scored.append((score, cand.selector))

        scored.sort(key=lambda pair: pair[0], reverse=True)
        seen: set[str] = set()
        results: list[str] = []
        for _, selector in scored:
            if selector in seen:
                continue
            seen.add(selector)
            results.append(selector)
            if len(results) >= max_suggestions:
                break
        return results

    def _find_model_match(
        self, requested_model: str, requested_provider: str | None, *, only_available: bool
    ) -> tuple[ProviderConfig, ModelConfig, llm_param.EffortLevel | None, str | None] | None:
        for provider in self._providers_for(requested_provider):
            if only_available and (provider.disabled or provider.is_api_key_missing()):
                continue
            resolved = _resolve_model_in_provider(provider, requested_model)
            if resolved is not None and (not only_available or not resolved[0].disabled):
                return provider, *resolved
        return None

    def _resolve_model_location(self, model_selector: str, *, only_available: bool) -> tuple[str, str] | None:
        requested_model, requested_provider = self._split_model_selector(model_selector)
        match = self._find_model_match(requested_model, requested_provider, only_available=only_available)
        if match is None:
            return None
        provider, model, effort, speed = match
        return _canonical_resolved_model_name(model, effort=effort, speed=speed), provider.provider_name

    def resolve_model_location(self, model_selector: str) -> tuple[str, str] | None:
        """Resolve a selector to (canonical_model_name, provider_name), without auth checks.

        - If the selector is provider-qualified, returns that provider.
        - If unqualified, returns the first provider that defines the model.
        """
        return self._resolve_model_location(model_selector, only_available=False)

    def resolve_model_location_prefer_available(self, model_selector: str) -> tuple[str, str] | None:
        """Resolve a selector to (canonical_model_name, provider_name), only considering usable providers."""
        return self._resolve_model_location(model_selector, only_available=True)

    def format_model_selector_for_display(self, selector: str) -> str:
        """Label a selector, preserving its modifiers and explicit provider qualification."""
        try:
            requested_model, requested_provider = self._split_model_selector(selector)
        except ValueError:
            return selector

        match = self._find_model_match(
            requested_model, requested_provider, only_available=True
        ) or self._find_model_match(requested_model, requested_provider, only_available=False)
        if match is None:
            return selector
        provider, model, effort, speed = match
        if not model.model_label:
            return selector
        display = llm_param.format_model_selector(model.model_label, effort=effort, speed=speed)
        if requested_provider is not None:
            return f"{display} ({provider.provider_label or provider.provider_name})"
        return display

    def parse_model_selector_modifiers(
        self,
        model_selector: str,
        *,
        prefer_available: bool = True,
    ) -> tuple[str, str | None, str | None] | None:
        """Decompose a selector into ``(base_selector, effective_effort, effective_speed)``."""
        try:
            requested_model, requested_provider = self._split_model_selector(model_selector)
        except ValueError:
            return None

        providers = self._providers_for(requested_provider)
        search_order = (
            [p for p in providers if not p.disabled and not p.is_api_key_missing()] + providers
            if prefer_available
            else providers
        )
        seen_providers: set[str] = set()
        for provider in search_order:
            if provider.provider_name in seen_providers:
                continue
            seen_providers.add(provider.provider_name)
            resolved = _resolve_model_in_provider(provider, requested_model)
            if resolved is None:
                continue
            model, effort, speed = resolved
            llm_cfg = self._build_llm_config(provider, model, effort=effort, speed=speed)
            return f"{model.model_name}@{provider.provider_name}", llm_cfg.effective_effort, llm_cfg.effective_speed
        return None

    def split_search_query_modifiers(self, query: str) -> tuple[str, str | None, str | None]:
        """Split modifier suffixes from a user model search query if it resolves to a known model.

        For example ``gpt-6.2-sol:high:fast@openai`` -> ``("gpt-6.2-sol@openai", "high", "fast")``,
        and ``opus:max`` -> ``("opus", "max", None)``. Queries without valid modifiers are
        returned unchanged with ``(None, None)``. The picker clamps effort for each matching row.
        """
        trimmed = query.strip()
        if ":" not in trimmed:
            return trimmed, None, None
        try:
            requested_model, requested_provider = self._split_model_selector(trimmed)
        except ValueError:
            return trimmed, None, None

        for provider in self._providers_for(requested_provider):
            if provider.disabled or provider.is_api_key_missing():
                continue
            resolved = _resolve_model_in_provider(provider, requested_model)
            if resolved is None or resolved[0].disabled:
                continue
            model, effort, speed = resolved
            if effort is None and speed is None:
                return trimmed, None, None
            clean_query = f"{model.model_name}@{requested_provider}" if requested_provider else model.model_name
            return clean_query, effort, speed
        return trimmed, None, None

    def get_model_config(self, model_name: str) -> llm_param.LLMConfigParameter:
        candidates = self.iter_model_config_candidates(model_name)
        if candidates:
            return candidates[0].llm_config

        requested_model, requested_provider = self._split_model_selector(model_name)
        for provider in self._providers_for(requested_provider):
            if provider.disabled:
                if requested_provider is not None:
                    raise ValueError(f"Provider '{provider.provider_name}' is disabled for: {model_name}")
                continue

            if provider.is_api_key_missing():
                if requested_provider is not None:
                    raise ValueError(
                        f"Provider '{provider.provider_name}' is not available (missing credentials) for: {model_name}"
                    )
                continue
            resolved = _resolve_model_in_provider(provider, requested_model)
            model = resolved[0] if resolved is not None else None
            if model is not None and model.disabled:
                if requested_provider is not None:
                    raise ValueError(
                        f"Model '{requested_model}' is disabled in provider '{provider.provider_name}' for: {model_name}"
                    )
                continue

        raise ValueError(f"Unknown model: {model_name}")

    @staticmethod
    def _build_llm_config(
        provider: ProviderConfig,
        model: ModelConfig,
        *,
        effort: llm_param.EffortLevel | None = None,
        speed: str | None = None,
    ) -> llm_param.LLMConfigParameter:
        provider_dump = provider.model_dump(exclude={"model_list", "provider_label", "disabled"})
        provider_dump["api_key"] = provider.get_resolved_api_key()
        for field in (
            "aws_access_key",
            "aws_secret_key",
            "aws_region",
            "aws_session_token",
            "aws_profile",
        ):
            _, provider_dump[field] = parse_env_var_syntax(provider_dump.get(field))
        config = llm_param.LLMConfigParameter(
            **provider_dump,
            **model.model_dump(exclude={"model_name", "model_label", "model_alias"}),
        )
        if effort is not None:
            config = llm_param.apply_effort_to_config(config, effort)
        if speed is not None:
            config = llm_param.apply_speed_to_config(config, speed)
        return config

    def iter_model_config_candidates(self, model_preference: ModelPreference) -> list[ModelConfigCandidate]:
        """Expand a model preference into concrete provider-qualified candidates.

        Unqualified selectors expand to all available providers in provider_list order.
        Provider-qualified selectors expand to only that provider.
        """

        candidates: list[ModelConfigCandidate] = []
        seen: set[str] = set()
        for model_selector in _iter_model_preference_values(model_preference):
            try:
                requested_model, requested_provider = self._split_model_selector(model_selector)
            except RemovedProviderError:
                raise
            except ValueError:
                continue

            for provider in self._providers_for(requested_provider):
                if provider.disabled or provider.is_api_key_missing():
                    continue

                resolved = _resolve_model_in_provider(provider, requested_model)
                if resolved is None or resolved[0].disabled:
                    continue
                model, effort, speed = resolved
                canonical_name = _canonical_resolved_model_name(model, effort=effort, speed=speed)
                selector = f"{canonical_name}@{provider.provider_name}"
                if selector in seen:
                    continue
                seen.add(selector)
                candidates.append(
                    ModelConfigCandidate(
                        selector=selector,
                        model_name=canonical_name,
                        provider=provider.provider_name,
                        llm_config=self._build_llm_config(provider, model, effort=effort, speed=speed),
                        base_model_name=model.model_name,
                        default_effort=model.effective_effort,
                        model_label=model.model_label,
                        provider_label=provider.provider_label,
                    )
                )

        return candidates

    def iter_model_config_candidates_with_preference_fallback(
        self,
        model_selector: str,
        fallback_preference: ModelPreference,
    ) -> list[ModelConfigCandidate]:
        """Resolve a selector, preserving fallback candidates from a preference chain.

        If ``model_selector`` appears in ``fallback_preference``, return that
        preference chain starting at the matching concrete candidate. Otherwise,
        return only the selector's own candidates.
        """

        primary_candidates = self.iter_model_config_candidates(model_selector)
        if not primary_candidates:
            return []

        fallback_candidates = self.iter_model_config_candidates(fallback_preference)
        if not fallback_candidates:
            return primary_candidates

        primary_selectors = {candidate.selector for candidate in primary_candidates}
        for index, candidate in enumerate(fallback_candidates):
            if candidate.selector in primary_selectors:
                return fallback_candidates[index:]

        return primary_candidates

    def iter_model_entries(self, only_available: bool = False, include_disabled: bool = True) -> list[ModelEntry]:
        """Return all model entries with their provider names.

        Args:
            only_available: If True, only return models from providers with valid API keys.
            include_disabled: If False, exclude models/providers with disabled=True.
        """
        return [
            ModelEntry(
                model_name=model.model_name,
                provider=provider.provider_name,
                provider_label=provider.provider_label,
                **model.model_dump(exclude={"model_name"}),
            )
            for provider in self.provider_list
            if include_disabled or not provider.disabled
            if not only_available or (not provider.disabled and not provider.is_api_key_missing())
            for model in provider.model_list
            if include_disabled or not model.disabled
        ]

    def _sync_user_config_from_merged(self, user_config: UserConfig) -> None:
        """Fold merged-config edits back into ``user_config``.

        Only values that differ from builtin defaults are kept, so the saved
        file stays minimal.
        """
        builtin = get_builtin_config()

        user_config.main_model = self.main_model if self.main_model != builtin.main_model else None
        user_config.model_efforts = self.model_efforts.copy()
        user_config.fast_model = self.fast_model if self.fast_model != builtin.fast_model else None
        user_config.compact_model = self.compact_model if self.compact_model != builtin.compact_model else None
        user_config.sub_agent_model_decision_tree = (
            self.sub_agent_model_decision_tree
            if self.sub_agent_model_decision_tree != builtin.sub_agent_model_decision_tree
            else None
        )
        user_config.theme = self.theme if self.theme != builtin.theme else None
        user_config.cache_warming = self.cache_warming if self.cache_warming != builtin.cache_warming else None
        user_config.web_search = self.web_search if self.web_search != builtin.web_search else None

        # For sub_agent_models, only save entries that differ from builtin
        user_sub_agent_models: dict[str, ModelPreference] = {}
        for key, value in self.sub_agent_models.items():
            if builtin.sub_agent_models.get(key) != value:
                user_sub_agent_models[key] = value
        user_config.sub_agent_models = user_sub_agent_models
        # Note: provider_list is NOT synced - user providers are already in user_config

    async def save(self) -> None:
        """Save user config to file without copying full builtin definitions.

        Only saves user-specific settings like main_model and custom providers.
        Partial user overrides for builtin providers may be written.
        Values that match builtin defaults are omitted to keep the file minimal.

        The write merges into a fresh read of the file: each Klaude process
        holds its own cached snapshot, so a blind overwrite would roll
        back whatever another process saved after this snapshot was loaded. Only
        the fields this process changed (relative to ``_user_config_baseline``)
        are applied on top of the current file contents.
        """
        # Get user config, creating one if needed
        user_config = self._user_config
        if user_config is None:
            user_config = UserConfig()

        self._sync_user_config_from_merged(user_config)

        target = await asyncio.to_thread(_read_user_config_for_merge)
        if target is None:
            # File is unreadable or invalid: fall back to a full overwrite from
            # this process's snapshot rather than dropping the change.
            target = user_config
        else:
            _apply_user_config_changes(
                target,
                baseline=self._user_config_baseline or UserConfig(),
                current=user_config,
            )

        # Keep the saved file compact (exclude defaults), but preserve explicit
        # overrides inside provider_list (e.g. `disabled: false` to re-enable a
        # builtin provider that is disabled by default).
        config_dict = target.model_dump(
            mode="json",
            exclude_none=True,
            exclude_defaults=True,
            exclude={"provider_list"},
        )

        provider_list = [p.model_dump(mode="json", exclude_none=True, exclude_unset=True) for p in target.provider_list]
        if provider_list:
            config_dict["provider_list"] = provider_list

        def _save_config() -> os.stat_result:
            # Write through a symlinked config instead of replacing the link, and
            # keep the target's mode: the config can hold plaintext api keys, and
            # dotfiles setups keep the real file somewhere else.
            target = config_path.resolve() if config_path.is_symlink() else config_path
            target.parent.mkdir(parents=True, exist_ok=True)
            yaml_content = yaml.dump(config_dict, default_flow_style=False, sort_keys=False)
            # Write beside the target and rename: the config watcher and other
            # klaude processes must never parse a half-written file.
            tmp_path = target.with_name(f"{target.name}.{uuid4().hex}.tmp")
            try:
                fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as file:
                    file.write(yaml_content or "")
                if target.exists():
                    tmp_path.chmod(stat.S_IMODE(target.stat().st_mode))
                saved_stat = tmp_path.stat()
                tmp_path.replace(target)
                return saved_stat
            except OSError:
                with contextlib.suppress(OSError):
                    tmp_path.unlink()
                raise

        saved_stat = await asyncio.to_thread(_save_config)

        # Re-stamp the config files: this write is ours, not an external edit.
        # Without it the next load_config would rebuild the merged instance and
        # drop in-memory changes that were not part of this save.
        from klaude_code.config.loader import load_config

        # A merged external edit must go through the normal reload/notice path.
        if target == user_config:
            load_config.sync_fingerprint(self, saved_stat=saved_stat)

        # These edits are now on disk. Advance the baseline so a later save only
        # re-applies changes made from here on, instead of replaying this delta
        # over whatever another process wrote in the meantime.
        object.__setattr__(self, "_user_config_baseline", user_config.model_copy(deep=True))


def _format_provider_routing(pr: llm_param.OpenRouterProviderRouting) -> str:
    items: list[str] = []
    if pr.sort:
        items.append(pr.sort)
    if pr.only:
        items.append(" > ".join(pr.only))
    if pr.order:
        items.append(" > ".join(pr.order))
    if pr.ignore:
        items.append(f"ignore {' > '.join(pr.ignore)}")
    return " · ".join(items) if items else ""


def format_model_params(model_params: llm_param.LLMConfigModelParameter) -> list[str]:
    parts: list[str] = []

    if model_params.thinking:
        if model_params.thinking.type == "adaptive":
            parts.append("adaptive thinking")
        elif model_params.thinking.reasoning_mode:
            if model_params.thinking.reasoning_effort:
                parts.append(
                    f"reasoning {model_params.thinking.reasoning_mode} {model_params.thinking.reasoning_effort}"
                )
            else:
                parts.append(f"reasoning {model_params.thinking.reasoning_mode}")
        elif model_params.thinking.reasoning_effort:
            parts.append(f"reasoning {model_params.thinking.reasoning_effort}")
        if model_params.thinking.reasoning_summary:
            parts.append(f"summary {model_params.thinking.reasoning_summary}")
        if model_params.thinking.budget_tokens:
            parts.append(f"thinking budget {model_params.thinking.budget_tokens}")

    if model_params.effort:
        parts.append(f"effort {model_params.effort}")

    if model_params.verbosity:
        parts.append(f"verbosity {model_params.verbosity}")

    speed = getattr(model_params, "speed", None)
    if speed:
        parts.append(f"{speed} mode")
    elif model_params.fast_mode:
        parts.append("fast mode")

    if model_params.cache_retention:
        parts.append(f"cache retention {model_params.cache_retention}")

    if not model_params.supports_vision:
        parts.append("no vision")

    if model_params.provider_routing:
        parts.append(f"provider routing {_format_provider_routing(model_params.provider_routing)}")

    return parts


def build_model_catalog_entry(entry: ModelEntry) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        selector=entry.selector,
        model_name=entry.model_name,
        model_label=entry.model_label,
        provider=entry.provider,
        provider_label=entry.provider_label,
        model_id=entry.model_id,
        model_alias=entry.model_alias,
        params=format_model_params(entry),
        supported_efforts=list(entry.supported_efforts),
        default_effort=entry.effective_effort,
        supported_speeds=list(entry.speeds.keys()),
    )


def format_model_id_for_display(config: Config, model_id: str, *, provider: str = "") -> str | None:
    """Return None for an unknown ID, or the raw ID if matches lack a common label."""
    provider = provider.casefold()
    labels = {
        model.model_label
        for entry in config.provider_list
        if not provider or entry.provider_name.casefold() == provider
        for model in entry.model_list
        if model.model_id == model_id or any(speed.model_id == model_id for speed in model.speeds.values())
    }
    if not labels:
        return None
    return (next(iter(labels)) or model_id) if len(labels) == 1 else model_id
