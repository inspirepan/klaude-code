"""Best-effort model labels for human-readable views of saved data."""

from klaude_code.config.config import Config
from klaude_code.config.loader import load_config


def load_model_display_config() -> Config | None:
    try:
        return load_config()
    except (ValueError, OSError, AttributeError):
        # Malformed model entries can fail in pre-validation hooks.
        return None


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
