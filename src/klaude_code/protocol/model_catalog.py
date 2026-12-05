from pydantic import BaseModel, Field

from klaude_code.protocol.llm_param import EffortLevel


class ModelCatalogEntry(BaseModel):
    selector: str
    model_name: str
    model_label: str | None = None
    provider: str
    provider_label: str | None = None
    model_id: str | None = None
    model_alias: list[str] = Field(default_factory=list)
    params: list[str] = Field(default_factory=list)
    supported_efforts: list[str] = Field(default_factory=list)
    default_effort: str | None = None
    supported_speeds: list[str] = Field(default_factory=list)


class ModelCatalog(BaseModel):
    models: list[ModelCatalogEntry]
    revision: int
    model_efforts: dict[str, EffortLevel] = Field(default_factory=dict)
