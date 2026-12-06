from dataclasses import dataclass
from typing import ClassVar

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.text import Text
from rich.tree import Tree

from klaude_code.config.formatters import format_number
from klaude_code.const import DEFAULT_MAX_TOKENS, LOW_CACHE_HIT_RATE_THRESHOLD
from klaude_code.protocol import events
from klaude_code.protocol.models import TaskMetadata, TaskMetadataItem, Usage
from klaude_code.tui.components.common import (
    create_grid,
    format_compact_token_values,
    format_elapsed_compact,
    format_pascal_case,
)
from klaude_code.tui.components.rich.theme import ThemeKey
from klaude_code.tui.layout import L0_CONTENT_INDENT, L1_MARK_PAD, L2_MARK_INDENT
from klaude_code.tui.transcript_detail import Detail

METADATA_MIN_DETAILS_WIDTH_FOR_SINGLE_LINE_IDENTITY = 60

TREE_GUIDE_WIDTH = L2_MARK_INDENT + L0_CONTENT_INDENT
_TREE_BRANCH = f"{L1_MARK_PAD}├─ "
_TREE_LAST_BRANCH = f"{L1_MARK_PAD}╰─ "
METRIC_COLUMN_GAP = 2
MIN_SUB_AGENTS_FOR_ALIGNMENT = 2


class _RoundedTree(Tree):
    TREE_GUIDES: ClassVar[list[tuple[str, str, str, str]]] = [
        (" " * TREE_GUIDE_WIDTH, f"{L1_MARK_PAD}│   ", f"{_TREE_BRANCH} ", f"{_TREE_LAST_BRANCH} ")
    ] * 3


def _currency_symbol(currency: str) -> str:
    return {"CNY": "¥", "USD": "$"}.get(currency, f"{currency} ")


def _positive_cost(metadata: TaskMetadata) -> tuple[str, float] | None:
    if metadata.usage is None or metadata.usage.total_cost is None or metadata.usage.total_cost <= 0:
        return None
    return metadata.usage.currency, metadata.usage.total_cost


def _total_costs(metadata: TaskMetadataItem) -> list[tuple[str, float]]:
    totals: dict[str, float] = {}
    for task in (metadata.main_agent, *metadata.sub_agent_task_metadata):
        cost = _positive_cost(task)
        if cost is None:
            continue
        currency, value = cost
        totals[currency] = totals.get(currency, 0.0) + value
    return list(totals.items())


def _build_total_cost_text(costs: list[tuple[str, float]], *, label: str = "total cost") -> Text:
    line = Text(label, style=ThemeKey.METADATA_DIM)
    if label:
        line.append(" ")
    for index, (currency, value) in enumerate(costs):
        if index:
            line.append(" ", style=ThemeKey.METADATA_DIM)
        line.append(f"{_currency_symbol(currency)}{value:.4f}", style=ThemeKey.METADATA_DIM)
    return line


def _model_display_name(metadata: TaskMetadata) -> str:
    return metadata.model_label or metadata.model_name


def _provider_display_name(metadata: TaskMetadata) -> str:
    provider = metadata.provider or ""
    if metadata.provider_label:
        # OpenRouter prefixes its reported upstream; other slashes may be part of a provider name.
        router, _, upstream = provider.partition("/")
        if router == "openrouter" and upstream:
            return f"{metadata.provider_label} / {upstream}"
        return metadata.provider_label
    return provider.rsplit("/", 1)[-1]


def _append_model_identity(identity: Text, model_name: str, provider: str) -> None:
    identity.append(model_name, style=ThemeKey.METADATA_MODEL)
    if provider:
        identity.append(f" via {provider}", style=ThemeKey.METADATA_MODEL_DIM)


def _should_split_sub_agent_identity(metadata: TaskMetadata, *, max_width: int) -> bool:
    if not metadata.sub_agent_name:
        return False

    name_cells = cell_len(f"{metadata.sub_agent_name} ")
    model_cells = cell_len(_model_display_name(metadata))
    one_line_cells = name_cells + 1 + model_cells
    split_cells = max(name_cells, model_cells)

    if one_line_cells - split_cells < 4:
        return False

    details_width = max_width - one_line_cells
    return details_width <= METADATA_MIN_DETAILS_WIDTH_FOR_SINGLE_LINE_IDENTITY


def _build_identity_text(metadata: TaskMetadata, *, split_sub_agent_and_model: bool) -> Text:
    identity = Text()
    has_description = bool(metadata.description)

    if metadata.sub_agent_name:
        identity.append_text(Text(f"{metadata.sub_agent_name} ", style=ThemeKey.METADATA_SUB_AGENT_NAME))
        if has_description:
            identity.append_text(Text(" ", style=ThemeKey.METADATA))
            identity.append_text(Text(metadata.description or "", style=ThemeKey.METADATA_ITALIC))

        if split_sub_agent_and_model:
            identity.append("\n")
        else:
            identity.append_text(Text(" ", style=ThemeKey.METADATA))
    elif has_description:
        identity.append_text(Text(metadata.description or "", style=ThemeKey.METADATA_ITALIC))
        identity.append_text(Text(" ", style=ThemeKey.METADATA_DIM))

    _append_model_identity(identity, _model_display_name(metadata), _provider_display_name(metadata))
    return identity


class _MetadataContent:
    def __init__(
        self,
        metadata: TaskMetadata,
        *,
        show_context_and_time: bool = True,
        show_step_count: bool = True,
        show_duration: bool = True,
        interrupted: bool = False,
    ) -> None:
        self.metadata = metadata
        self.show_context_and_time = show_context_and_time
        self.show_step_count = show_step_count
        self.show_duration = show_duration
        self.interrupted = interrupted

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        max_width = max(1, getattr(options, "max_width", options.size.width))
        identity = _build_identity_text(
            self.metadata,
            split_sub_agent_and_model=_should_split_sub_agent_identity(self.metadata, max_width=max_width),
        )
        if self.interrupted:
            if identity.plain:
                identity.append(" ", style=ThemeKey.METADATA_DIM)
            identity.append("interrupted", style=ThemeKey.INTERRUPT)

        content = _build_metadata_content(
            self.metadata,
            identity=identity,
            show_context_and_time=self.show_context_and_time,
            show_step_count=self.show_step_count,
            show_duration=self.show_duration,
        )
        yield content


@dataclass
class _MetricCell:
    """One metric field: a fixed label, a right-alignable value, and an optional suffix."""

    label: str
    value: str
    value_style: str = ThemeKey.METADATA_DIM
    suffix: str = ""
    suffix_style: str = ThemeKey.METADATA_DIM


# Column order shared by the flow-style details line and the aligned layout.
_METRIC_COLUMNS = ["in", "cache", "cache_write", "out", "thought", "ctx", "cost", "time", "tps", "steps"]


def _net_input_tokens(usage: Usage) -> int:
    cache_tokens = usage.cached_tokens + usage.cache_write_tokens
    if usage.input_tokens < cache_tokens:
        # The recorded input cannot include both cache counts (legacy Bedrock).
        return usage.input_tokens
    return usage.input_tokens - cache_tokens


def _build_metric_cells(
    metadata: TaskMetadata,
    *,
    show_context_and_time: bool = True,
    show_step_count: bool = True,
    show_duration: bool = True,
) -> dict[str, _MetricCell]:
    """Build metric cells keyed by column name, in _METRIC_COLUMNS order."""
    cells: dict[str, _MetricCell] = {}
    usage = metadata.usage

    if usage is not None:
        input_tokens = _net_input_tokens(usage)
        output_tokens = max(usage.output_tokens - usage.reasoning_tokens, 0)

        cells["in"] = _MetricCell("in", format_number(input_tokens))
        if usage.cached_tokens > 0:
            rate_suffix = ""
            rate_style: str = ThemeKey.METADATA_DIM
            rate = usage.cache_hit_rate
            if input_tokens == usage.input_tokens:
                rate = usage.cached_tokens / (input_tokens + usage.cached_tokens + usage.cache_write_tokens)
            if rate is not None:
                if rate >= 0.995:
                    rate_style = ThemeKey.METADATA_GREEN
                elif rate >= LOW_CACHE_HIT_RATE_THRESHOLD:
                    rate_style = ThemeKey.METADATA_DIM
                else:
                    rate_style = ThemeKey.WARN
                rate_suffix = f" ({rate:.0%})"
            cells["cache"] = _MetricCell(
                "cache", format_number(usage.cached_tokens), suffix=rate_suffix, suffix_style=rate_style
            )
        if usage.cache_write_tokens > 0:
            cells["cache_write"] = _MetricCell("cache write", format_number(usage.cache_write_tokens))
        cells["out"] = _MetricCell("out", format_number(output_tokens))
        if usage.reasoning_tokens > 0:
            cells["thought"] = _MetricCell("thought", format_number(usage.reasoning_tokens))

        if show_context_and_time and usage.context_usage_percent is not None:
            context_size = format_number(usage.context_size or 0)
            effective_limit = (usage.context_limit or 0) - (usage.max_tokens or DEFAULT_MAX_TOKENS)
            effective_limit_str = format_number(effective_limit) if effective_limit > 0 else "?"
            cells["ctx"] = _MetricCell(
                "",
                f"{context_size}/{effective_limit_str}",
                value_style=ThemeKey.METADATA_CONTEXT,
                suffix=f" ({usage.context_usage_percent:.1f}%)",
                suffix_style=ThemeKey.METADATA_CONTEXT,
            )

        if usage.total_cost is not None:
            currency_symbol = _currency_symbol(usage.currency)
            cells["cost"] = _MetricCell("cost", f"{currency_symbol}{usage.total_cost:.4f}")

    if show_duration and show_context_and_time and metadata.task_duration_s is not None:
        cells["time"] = _MetricCell("", format_elapsed_compact(metadata.task_duration_s))

    if usage is not None and usage.throughput_tps is not None:
        cells["tps"] = _MetricCell("", f"{usage.throughput_tps:.1f}", suffix=" tok/s")

    if show_step_count and show_context_and_time and metadata.step_count > 0:
        suffix = " step" if metadata.step_count == 1 else " steps"
        cells["steps"] = _MetricCell("", str(metadata.step_count), suffix=suffix)

    return {key: cells[key] for key in _METRIC_COLUMNS if key in cells}


def _build_details_text(cells: dict[str, _MetricCell]) -> Text | None:
    """Render metric cells as a space-separated line."""
    if not cells:
        return None

    parts: list[Text] = []
    for cell in cells.values():
        part = Text()
        if cell.label:
            part.append(f"{cell.label} ", style=ThemeKey.METADATA_DIM)
        part.append(cell.value, style=cell.value_style)
        if cell.suffix:
            part.append(cell.suffix, style=cell.suffix_style)
        parts.append(part)
    return Text(" ", style=ThemeKey.METADATA_DIM).join(parts)


def _build_metadata_content(
    metadata: TaskMetadata,
    *,
    identity: Text,
    show_context_and_time: bool = True,
    show_step_count: bool = True,
    show_duration: bool = True,
) -> RenderableType:
    """Build the content renderable for a single metadata block."""
    details = _build_details_text(
        _build_metric_cells(
            metadata,
            show_context_and_time=show_context_and_time,
            show_step_count=show_step_count,
            show_duration=show_duration,
        )
    )
    if details is None:
        return identity
    return Group(identity, details)


def render_metadata_content(
    metadata: TaskMetadata,
    *,
    show_context_and_time: bool = True,
    show_step_count: bool = True,
    show_duration: bool = True,
    interrupted: bool = False,
) -> RenderableType:
    """Render one metadata entry using the shared responsive identity and metrics."""
    return _MetadataContent(
        metadata,
        show_context_and_time=show_context_and_time,
        show_step_count=show_step_count,
        show_duration=show_duration,
        interrupted=interrupted,
    )


@dataclass
class SessionMetadataContent:
    """Status details with atomic metric wrapping; cost is rendered by the caller."""

    metadata: TaskMetadata
    show_context_and_time: bool = True

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        metadata = self.metadata
        identity = _build_identity_text(
            metadata.model_copy(update={"description": None}), split_sub_agent_and_model=False
        )
        if metadata.description:
            title = Text(metadata.description, style=ThemeKey.SESSION_STATUS)
            if title.cell_len + identity.cell_len + 2 <= options.max_width:
                title.append("  ")
                title.append_text(identity)
                yield title
            else:
                yield title
                yield identity
        else:
            yield identity

        cells = _build_metric_cells(metadata, show_context_and_time=self.show_context_and_time)
        cells.pop("cost", None)
        if "ctx" in cells:
            cells["ctx"].label = "ctx"
        line = Text()
        for key, cell in cells.items():
            part = _build_details_text({key: cell})
            if part is None:
                continue
            if line.plain and line.cell_len + part.cell_len + 3 > options.max_width:
                yield line
                line = Text()
            if line.plain:
                line.append(" · ", style=ThemeKey.METADATA_DIM)
            line.append_text(part)
        if line.plain:
            yield line
        if metadata.usage is None:
            yield Text("Usage unavailable", style=ThemeKey.METADATA_DIM)


def _build_aligned_metric_line(
    cells: dict[str, _MetricCell],
    *,
    columns: list[str],
    label_widths: dict[str, int],
    value_widths: dict[str, int],
    suffix_widths: dict[str, int],
) -> Text:
    """Render metric cells as one line with columns padded to the shared widths."""
    line = Text()
    for index, column in enumerate(columns):
        if index > 0:
            line.append(" " * METRIC_COLUMN_GAP)
        label_width = label_widths[column]
        cell = cells.get(column)
        if cell is None:
            line.append(" " * (label_width + (1 if label_width else 0) + value_widths[column] + suffix_widths[column]))
            continue
        if label_width:
            line.append(f"{cell.label} ".ljust(label_width + 1), style=ThemeKey.METADATA_DIM)
        value_pad = value_widths[column] - cell_len(cell.value)
        if value_pad > 0:
            line.append(" " * value_pad)
        line.append(cell.value, style=cell.value_style)
        if cell.suffix:
            line.append(cell.suffix, style=cell.suffix_style)
        suffix_pad = suffix_widths[column] - cell_len(cell.suffix)
        if suffix_pad > 0:
            line.append(" " * suffix_pad)
    line.rstrip()
    return line


def _build_aligned_identity_line(metadata: TaskMetadata, *, badge_width: int, description_width: int) -> Text:
    """Render a sub-agent identity line with badge/description columns padded to shared widths."""
    line = Text()
    if badge_width:
        badge = f"{metadata.sub_agent_name} " if metadata.sub_agent_name else ""
        if badge:
            line.append(badge, style=ThemeKey.METADATA_SUB_AGENT_NAME)
        line.append(" " * (badge_width - cell_len(badge) + 1))
    if description_width:
        description = metadata.description or ""
        if description:
            line.append(description, style=ThemeKey.METADATA_ITALIC)
        line.append(" " * (description_width - cell_len(description) + METRIC_COLUMN_GAP))
    _append_model_identity(line, _model_display_name(metadata), _provider_display_name(metadata))
    line.rstrip()
    return line


def _build_aligned_sub_agent_rows(
    sub_agents: list[TaskMetadata],
    *,
    max_width: int,
) -> list[RenderableType] | None:
    """Build two-line rows (identity + metrics) with columns aligned across sub-agents.

    Returns None when the aligned metrics line would not fit in max_width.
    """
    all_cells = [_build_metric_cells(meta) for meta in sub_agents]
    columns = [column for column in _METRIC_COLUMNS if any(column in cells for cells in all_cells)]
    if not columns:
        return None

    label_widths: dict[str, int] = {}
    value_widths: dict[str, int] = {}
    suffix_widths: dict[str, int] = {}
    for column in columns:
        column_cells = [cells[column] for cells in all_cells if column in cells]
        label_widths[column] = max(cell_len(cell.label) for cell in column_cells)
        value_widths[column] = max(cell_len(cell.value) for cell in column_cells)
        suffix_widths[column] = max(cell_len(cell.suffix) for cell in column_cells)

    total_width = METRIC_COLUMN_GAP * (len(columns) - 1)
    for column in columns:
        label_width = label_widths[column]
        total_width += label_width + (1 if label_width else 0) + value_widths[column] + suffix_widths[column]
    if total_width + TREE_GUIDE_WIDTH > max_width:
        return None

    badge_width = max(
        (cell_len(f"{meta.sub_agent_name} ") for meta in sub_agents if meta.sub_agent_name),
        default=0,
    )
    description_width = max((cell_len(meta.description or "") for meta in sub_agents), default=0)

    rows: list[RenderableType] = []
    for meta, cells in zip(sub_agents, all_cells, strict=True):
        identity = _build_aligned_identity_line(meta, badge_width=badge_width, description_width=description_width)
        if cells:
            metrics = _build_aligned_metric_line(
                cells,
                columns=columns,
                label_widths=label_widths,
                value_widths=value_widths,
                suffix_widths=suffix_widths,
            )
            rows.append(Group(identity, metrics))
        else:
            rows.append(identity)
    return rows


_COMPACT_TOKEN_COLUMNS = ("in", "cache", "cache_write", "out", "thought")
_COMPACT_TOKEN_DROP_ORDER = ("cache_write", "thought", "cache")


def _compact_token_values(metadata: TaskMetadata) -> dict[str, str]:
    usage = metadata.usage
    if usage is None:
        return {}
    return format_compact_token_values(
        input_tokens=_net_input_tokens(usage),
        cached_tokens=usage.cached_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        output_tokens=max(usage.output_tokens - usage.reasoning_tokens, 0),
        reasoning_tokens=usage.reasoning_tokens,
    )


def _truncate_to_cells(value: str, max_cells: int) -> str:
    if max_cells <= 0:
        return ""
    text = Text(value)
    text.truncate(max_cells, overflow="ellipsis")
    return text.plain[:-2] + "…" if text.plain.endswith(" …") else text.plain


def _build_compact_identity(
    *,
    sub_agent_name: str,
    description: str,
    model_name: str,
    provider: str,
) -> Text:
    identity = Text()
    if sub_agent_name:
        identity.append(sub_agent_name, style=ThemeKey.METADATA_SUB_AGENT_NAME_COMPACT)
        if description:
            identity.append(": ", style=ThemeKey.METADATA_DIM)
            identity.append(description, style=ThemeKey.METADATA_ITALIC)
    if model_name:
        if identity.plain:
            identity.append(" ", style=ThemeKey.METADATA_DIM)
        _append_model_identity(identity, model_name, provider)
    return identity


def _build_compact_row(
    metadata: TaskMetadata,
    *,
    prefix: str,
    max_width: int,
    interrupted: bool = False,
    show_duration: bool = True,
) -> Text:
    sub_agent_name = format_pascal_case(metadata.sub_agent_name) if metadata.sub_agent_name else ""
    description = " ".join((metadata.description or "").split())
    model_name = " ".join(_model_display_name(metadata).split())
    provider = " ".join(_provider_display_name(metadata).split()) if model_name else ""
    show_cost = _positive_cost(metadata) is not None
    hidden_tokens: set[str] = set()
    token_values = _compact_token_values(metadata)

    def build(*, include_tail: bool = True) -> Text:
        groups: list[Text] = []
        identity = _build_compact_identity(
            sub_agent_name=sub_agent_name,
            description=description,
            model_name=model_name,
            provider=provider,
        )
        if identity.plain:
            groups.append(identity)

        tokens = [
            token_values[key] for key in _COMPACT_TOKEN_COLUMNS if key in token_values and key not in hidden_tokens
        ]
        if tokens:
            groups.append(Text(" ".join(tokens), style=ThemeKey.METADATA_DIM))

        cost = _positive_cost(metadata)
        if show_cost and cost is not None:
            currency, value = cost
            groups.append(Text(f"{_currency_symbol(currency)}{value:.4f}", style=ThemeKey.METADATA_DIM))
        if include_tail and show_duration and metadata.task_duration_s is not None:
            groups.append(Text(format_elapsed_compact(metadata.task_duration_s), style=ThemeKey.METADATA_DIM))
        if include_tail and interrupted:
            groups.append(Text("interrupted", style=ThemeKey.INTERRUPT))

        line = Text(prefix, style=ThemeKey.METADATA_DIM)
        if groups:
            line.append(" ")
            line.append_text(Text(" ", style=ThemeKey.METADATA_DIM).join(groups))
        return line

    line = build()
    if cell_len(line.plain) <= max_width:
        return line

    if description:
        overflow = cell_len(line.plain) - max_width
        target_width = cell_len(description) - overflow
        description = _truncate_to_cells(description, target_width) if target_width >= 2 else ""
        line = build()
        if cell_len(line.plain) <= max_width:
            return line
        description = ""
        line = build()
        if cell_len(line.plain) <= max_width:
            return line

    if provider:
        provider = ""
        line = build()
        if cell_len(line.plain) <= max_width:
            return line

    if show_cost:
        show_cost = False
        line = build()
        if cell_len(line.plain) <= max_width:
            return line

    if model_name:
        line = build()
        overflow = cell_len(line.plain) - max_width
        target_width = cell_len(model_name) - overflow
        model_name = _truncate_to_cells(model_name, target_width) if target_width >= 2 else ""
        line = build()
        if cell_len(line.plain) <= max_width:
            return line

    for token_key in _COMPACT_TOKEN_DROP_ORDER:
        if token_key not in token_values:
            continue
        hidden_tokens.add(token_key)
        line = build()
        if cell_len(line.plain) <= max_width:
            return line

    if sub_agent_name:
        overflow = cell_len(line.plain) - max_width
        target_width = cell_len(sub_agent_name) - overflow
        sub_agent_name = _truncate_to_cells(sub_agent_name, target_width) if target_width >= 2 else ""
        line = build()
        if cell_len(line.plain) <= max_width:
            return line

    tail_groups: list[Text] = []
    if show_duration and metadata.task_duration_s is not None:
        tail_groups.append(Text(format_elapsed_compact(metadata.task_duration_s), style=ThemeKey.METADATA_DIM))
    if interrupted:
        tail_groups.append(Text("interrupted", style=ThemeKey.INTERRUPT))
    if tail_groups:
        tail = Text(" ", style=ThemeKey.METADATA_DIM).join(tail_groups)
        core = build(include_tail=False)
        separator_width = 1
        core_width = max_width - cell_len(tail.plain) - separator_width
        if core_width >= cell_len(prefix):
            core.truncate(core_width, overflow="ellipsis")
            core.append(" ", style=ThemeKey.METADATA_DIM)
            core.append_text(tail)
            return core
        if interrupted:
            state = Text(prefix, style=ThemeKey.METADATA_DIM)
            state.append(" ")
            state.append("interrupted", style=ThemeKey.INTERRUPT)
            state.truncate(max_width, overflow="ellipsis")
            return state

    line.truncate(max_width, overflow="ellipsis")
    return line


def _build_compact_total_cost_row(costs: list[tuple[str, float]], *, prefix: str, max_width: int) -> Text:
    line = Text()
    for label in ("total cost", "total", ""):
        line = Text(prefix, style=ThemeKey.METADATA_DIM)
        line.append(" ")
        line.append_text(_build_total_cost_text(costs, label=label))
        if cell_len(line.plain) <= max_width:
            return line
    line.truncate(max_width, overflow="ellipsis")
    return line


def _has_compact_content(metadata: TaskMetadata, *, interrupted: bool = False) -> bool:
    return bool(
        _model_display_name(metadata)
        or metadata.sub_agent_name
        or metadata.description
        or metadata.usage is not None
        or metadata.task_duration_s is not None
        or interrupted
    )


class _CompactTaskMetadataRenderable:
    def __init__(self, metadata: TaskMetadataItem, *, interrupted: bool) -> None:
        self.metadata = metadata
        self.interrupted = interrupted

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        del console
        max_width = max(1, getattr(options, "max_width", options.size.width))
        sub_agents = self.metadata.sub_agent_task_metadata
        costs = _total_costs(self.metadata) if sub_agents else []
        lines: list[Text] = [
            _build_compact_row(
                self.metadata.main_agent,
                prefix="•",
                max_width=max_width,
                interrupted=self.interrupted,
                # The main-agent duration is already shown on the turn timing
                # line above this block (compact view only).
                show_duration=False,
            )
        ]

        for index, metadata in enumerate(sub_agents):
            lines.append(
                _build_compact_row(
                    metadata,
                    prefix=_TREE_BRANCH if costs or index < len(sub_agents) - 1 else _TREE_LAST_BRANCH,
                    max_width=max_width,
                )
            )
        if costs:
            lines.append(_build_compact_total_cost_row(costs, prefix=_TREE_LAST_BRANCH, max_width=max_width))
        yield Group(*lines)


class _TaskMetadataRenderable:
    """Width-aware renderer for a task metadata block (main agent + sub-agent tree)."""

    def __init__(
        self, metadata: TaskMetadataItem, *, interrupted: bool, background_task_description: str | None
    ) -> None:
        self.metadata = metadata
        self.interrupted = interrupted
        self.background_task_description = background_task_description

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        max_width = max(1, getattr(options, "max_width", options.size.width))
        main = self.metadata.main_agent
        sub_agents = self.metadata.sub_agent_task_metadata
        if self.metadata.background_task_id is not None:
            grid = create_grid()
            entries = sub_agents or ([main] if _has_compact_content(main) or self.background_task_description else [])
            for index, meta in enumerate(entries):
                if index == 0 and not meta.description and self.background_task_description:
                    meta = meta.model_copy(update={"description": self.background_task_description})
                grid.add_row(
                    Text("•", style=ThemeKey.METADATA),
                    render_metadata_content(meta, interrupted=self.interrupted),
                )
            yield grid
            costs = _total_costs(self.metadata) if len(sub_agents) > 1 else []
            if costs:
                yield _build_total_cost_text(costs)
            return

        main_content = render_metadata_content(main, interrupted=self.interrupted)

        grid = create_grid()
        grid.add_row(Text("•", style=ThemeKey.METADATA), main_content)
        if not sub_agents:
            yield grid
            return

        tree = _RoundedTree(grid, guide_style=ThemeKey.METADATA_DIM)

        aligned_rows: list[RenderableType] | None = None
        if len(sub_agents) >= MIN_SUB_AGENTS_FOR_ALIGNMENT:
            aligned_rows = _build_aligned_sub_agent_rows(sub_agents, max_width=max_width)
        if aligned_rows is not None:
            for row in aligned_rows:
                tree.add(row)
        else:
            for meta in sub_agents:
                tree.add(render_metadata_content(meta))

        total_costs = _total_costs(self.metadata)
        if total_costs:
            tree.add(_build_total_cost_text(total_costs))
        yield tree


def render_task_metadata(
    e: events.TaskMetadataEvent, *, detail: Detail = Detail.FULL, background_task_description: str | None = None
) -> RenderableType | None:
    """Render task metadata including main agent and sub-agents."""
    interrupted = e.is_partial or e.metadata.is_partial
    if detail.is_compact:
        has_content = _has_compact_content(e.metadata.main_agent, interrupted=interrupted) or any(
            _has_compact_content(metadata) for metadata in e.metadata.sub_agent_task_metadata
        )
        if not has_content:
            return None
        return _CompactTaskMetadataRenderable(e.metadata, interrupted=interrupted)
    return _TaskMetadataRenderable(
        e.metadata, interrupted=interrupted, background_task_description=background_task_description
    )
