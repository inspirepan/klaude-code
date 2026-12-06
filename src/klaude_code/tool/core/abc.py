import string
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import TypeVar

from pydantic import ValidationError

from klaude_code.protocol import llm_param, message
from klaude_code.tool.core.context import ToolContext


def load_desc(path: Path, substitutions: dict[str, str] | None = None) -> str:
    """Load a tool description from a file, with optional substitutions."""
    description = path.read_text(encoding="utf-8")
    if substitutions:
        description = string.Template(description).substitute(substitutions)
    return description


class ToolABC(ABC):
    @classmethod
    def metadata(cls) -> "ToolMetadata":
        return ToolMetadata()

    @classmethod
    @abstractmethod
    def schema(cls) -> llm_param.ToolSchema:
        raise NotImplementedError

    @classmethod
    @abstractmethod
    async def call(cls, arguments: str, context: ToolContext) -> message.ToolResultMessage:
        raise NotImplementedError


def format_validation_error(exc: Exception, *, max_issues: int = 5) -> str:
    """Format Pydantic / JSON argument validation failures compactly for the model."""
    if isinstance(exc, ValidationError):
        errors = exc.errors()
        lines: list[str] = []
        for err in errors[:max_issues]:
            loc = ".".join(str(part) for part in err.get("loc", ())) or "arguments"
            msg = str(err.get("msg", "invalid value"))
            lines.append(f"- {loc}: {msg}")
        remaining = len(errors) - len(lines)
        if remaining > 0:
            lines.append(f"- (+{remaining} more validation errors)")
        body = "\n".join(lines)
        return f"Invalid arguments:\n{body}\nPlease fix the arguments and retry."
    return f"Invalid arguments: {exc}"


class ToolConcurrencyPolicy(str, Enum):
    SEQUENTIAL = "sequential"
    CONCURRENT = "concurrent"
    CONCURRENT_WRITE = "concurrent_write"


@dataclass(frozen=True)
class ToolMetadata:
    concurrency_policy: ToolConcurrencyPolicy = ToolConcurrencyPolicy.SEQUENTIAL


_REGISTRY: dict[str, type[ToolABC]] = {}

T = TypeVar("T", bound=ToolABC)


def register(name: str) -> Callable[[type[T]], type[T]]:
    def _decorator(cls: type[T]) -> type[T]:
        _REGISTRY[name] = cls
        return cls

    return _decorator


def get_tool_schemas(tool_names: list[str]) -> list[llm_param.ToolSchema]:
    schemas: list[llm_param.ToolSchema] = []
    for tool_name in tool_names:
        if tool_name not in _REGISTRY:
            raise ValueError(f"Unknown Tool: {tool_name}")
        schemas.append(_REGISTRY[tool_name].schema())
    return schemas


def get_registry() -> dict[str, type[ToolABC]]:
    """Get the global tool registry."""
    return _REGISTRY
