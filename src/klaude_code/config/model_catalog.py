from klaude_code.config.config import ModelEntry
from klaude_code.config.formatters import format_model_params
from klaude_code.protocol.model_catalog import ModelCatalogEntry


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
