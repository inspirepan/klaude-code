"""Cost command for aggregating usage statistics across all sessions."""

import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pydantic
import typer
from rich.box import Box
from rich.console import Console
from rich.markup import escape
from rich.table import Table

from klaude_code.agent.session_stats import format_cost, format_tokens
from klaude_code.config.model_display import format_model_id_for_display, load_model_display_config
from klaude_code.protocol import message
from klaude_code.protocol.models import TaskMetadata, TaskMetadataItem, Usage
from klaude_code.session.codec import decode_jsonl_line

ASCII_HORIZONAL = Box(" -- \n    \n -- \n    \n -- \n -- \n    \n -- \n")
COST_CACHE_VERSION = 3
COST_CACHE_PATH = Path.home() / ".klaude" / "cache" / "cost_cache.json"
SPLIT_SUB_PROVIDER = False


@dataclass
class ModelUsageStats:
    """Aggregated usage stats for a single"""

    model_name: str
    provider: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cached_tokens: int = 0
    cache_write_tokens: int = 0
    cost_usd: float = 0.0
    cost_cny: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def non_cached_input_tokens(self) -> int:
        """Non-cached prompt tokens.

        We store `input_tokens` as the provider-reported prompt token count, which
        includes cached and cache-write tokens for providers that support prompt caching.
        """

        return max(0, self.input_tokens - self.cached_tokens - self.cache_write_tokens)

    def add_usage(self, usage: Usage) -> None:
        self.input_tokens += usage.net_input_tokens + usage.cached_tokens + usage.cache_write_tokens
        self.output_tokens += usage.output_tokens
        self.cached_tokens += usage.cached_tokens
        self.cache_write_tokens += usage.cache_write_tokens
        if usage.total_cost is not None:
            if usage.currency == "CNY":
                self.cost_cny += usage.total_cost
            else:
                self.cost_usd += usage.total_cost


ModelKey = tuple[str, str]  # (model_name, provider)


@dataclass
class SubProviderGroup:
    """Group of models under a sub-provider."""

    name: str
    models: list[ModelUsageStats]
    total: ModelUsageStats


@dataclass
class ProviderGroup:
    """Group of models/sub-providers under a top-level provider."""

    name: str
    sub_providers: dict[str, SubProviderGroup]  # empty if no sub-providers
    models: list[ModelUsageStats]  # direct models (when no sub-provider)
    total: ModelUsageStats


def _sort_by_cost(stats: ModelUsageStats) -> tuple[float, float]:
    return (-stats.cost_usd, -stats.cost_cny)


def group_models_by_provider(
    models: dict[ModelKey, ModelUsageStats],
    *,
    split_sub_provider: bool = SPLIT_SUB_PROVIDER,
) -> dict[str, ProviderGroup]:
    """Group models by provider hierarchy.

    Group by the part before the first slash, with separate subgroups if requested.

    Returns dict of ProviderGroup sorted by cost desc.
    """
    provider_groups: dict[str, ProviderGroup] = {}

    for stats in models.values():
        top_provider, _, upstream = (stats.provider or "(unknown)").partition("/")
        sub_provider = upstream if split_sub_provider else ""

        # Initialize top-level provider group
        if top_provider not in provider_groups:
            provider_groups[top_provider] = ProviderGroup(
                name=top_provider,
                sub_providers={},
                models=[],
                total=ModelUsageStats(model_name=top_provider),
            )

        group = provider_groups[top_provider]

        # Accumulate to top-level total
        group.total.input_tokens += stats.input_tokens
        group.total.output_tokens += stats.output_tokens
        group.total.cached_tokens += stats.cached_tokens
        group.total.cache_write_tokens += stats.cache_write_tokens
        group.total.cost_usd += stats.cost_usd
        group.total.cost_cny += stats.cost_cny

        if sub_provider:
            # Has sub-provider, add to sub-provider group
            if sub_provider not in group.sub_providers:
                group.sub_providers[sub_provider] = SubProviderGroup(
                    name=sub_provider,
                    models=[],
                    total=ModelUsageStats(model_name=sub_provider),
                )
            sub_group = group.sub_providers[sub_provider]
            sub_group.models.append(stats)
            sub_group.total.input_tokens += stats.input_tokens
            sub_group.total.output_tokens += stats.output_tokens
            sub_group.total.cached_tokens += stats.cached_tokens
            sub_group.total.cache_write_tokens += stats.cache_write_tokens
            sub_group.total.cost_usd += stats.cost_usd
            sub_group.total.cost_cny += stats.cost_cny
        else:
            # No sub-provider, merge by model_name
            existing = next((m for m in group.models if m.model_name == stats.model_name), None)
            if existing:
                existing.input_tokens += stats.input_tokens
                existing.output_tokens += stats.output_tokens
                existing.cached_tokens += stats.cached_tokens
                existing.cache_write_tokens += stats.cache_write_tokens
                existing.cost_usd += stats.cost_usd
                existing.cost_cny += stats.cost_cny
            else:
                group.models.append(stats)

    # Sort everything by cost
    for group in provider_groups.values():
        group.models.sort(key=_sort_by_cost)
        for sub_group in group.sub_providers.values():
            sub_group.models.sort(key=_sort_by_cost)
        # Sort sub-providers by cost
        group.sub_providers = dict(sorted(group.sub_providers.items(), key=lambda x: _sort_by_cost(x[1].total)))

    # Sort top-level providers by cost
    sorted_groups = dict(sorted(provider_groups.items(), key=lambda x: _sort_by_cost(x[1].total)))

    return sorted_groups


@dataclass
class DailyStats:
    """Aggregated stats for a single day."""

    date: str
    by_model: dict[ModelKey, ModelUsageStats] = field(default_factory=lambda: dict[ModelKey, ModelUsageStats]())

    def add_task_metadata(self, meta: TaskMetadata, date_str: str) -> None:
        """Add a TaskMetadata to this day's stats."""
        del date_str  # unused, date is already set
        if not meta.usage or not meta.model_name:
            return

        provider = meta.provider or meta.usage.provider or ""
        model_key: ModelKey = (meta.model_name, provider)

        if model_key not in self.by_model:
            self.by_model[model_key] = ModelUsageStats(model_name=meta.model_name, provider=provider)

        self.by_model[model_key].add_usage(meta.usage)


def _load_cost_cache() -> dict[str, Any]:
    try:
        raw = json.loads(COST_CACHE_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": COST_CACHE_VERSION, "sessions": {}}

    if not isinstance(raw, dict):
        return {"version": COST_CACHE_VERSION, "sessions": {}}

    data = cast(dict[str, Any], raw)

    if data.get("version") != COST_CACHE_VERSION:
        return {"version": COST_CACHE_VERSION, "sessions": {}}

    if not isinstance(data.get("sessions"), dict):
        data["sessions"] = {}

    return data


def _save_cost_cache(cache: dict[str, Any]) -> None:
    COST_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = COST_CACHE_PATH.with_suffix(".tmp")
    payload = json.dumps(cache, ensure_ascii=True, indent=2, sort_keys=True)
    tmp_path.write_text(payload, encoding="utf-8")
    tmp_path.replace(COST_CACHE_PATH)


def _is_cache_entry_valid(entry: dict[str, Any], events_path: Path) -> bool:
    try:
        stat = events_path.stat()
    except OSError:
        return False

    return entry.get("mtime_ns") == stat.st_mtime_ns and entry.get("size") == stat.st_size


def _apply_entries(daily_stats: dict[str, DailyStats], entries: list[dict[str, Any]]) -> bool:
    try:
        for entry in entries:
            date_str = str(entry["date"])
            model_name = str(entry["model_name"])
            provider = entry.get("provider") or ""
            input_tokens = int(entry["input_tokens"])
            output_tokens = int(entry["output_tokens"])
            cached_tokens = int(entry["cached_tokens"])
            cache_write_tokens = int(entry.get("cache_write_tokens", 0))
            cost_usd = float(entry["cost_usd"])
            cost_cny = float(entry["cost_cny"])

            day_stats = daily_stats.setdefault(date_str, DailyStats(date=date_str))

            model_key = (model_name, provider)
            stats = day_stats.by_model.setdefault(model_key, ModelUsageStats(model_name=model_name, provider=provider))

            stats.input_tokens += input_tokens
            stats.output_tokens += output_tokens
            stats.cached_tokens += cached_tokens
            stats.cache_write_tokens += cache_write_tokens
            stats.cost_usd += cost_usd
            stats.cost_cny += cost_cny
    except (KeyError, TypeError, ValueError):
        return False

    return True


def _aggregate_session_entries(events_path: Path) -> list[dict[str, Any]]:
    per_day: dict[str, DailyStats] = {}

    for date_str, item in _iter_cost_entries(events_path):
        day_stats = per_day.setdefault(date_str, DailyStats(date=date_str))

        if isinstance(item, TaskMetadataItem):
            day_stats.add_task_metadata(item.main_agent, date_str)
            for sub_meta in item.sub_agent_task_metadata:
                day_stats.add_task_metadata(sub_meta, date_str)
        elif item.usage is not None:
            day_stats.add_task_metadata(
                TaskMetadata(
                    model_name=item.usage.model_name or item.model or "",
                    provider=item.usage.provider or item.provider,
                    usage=item.usage,
                ),
                date_str,
            )

    entries: list[dict[str, Any]] = []
    for date_str, day_stats in per_day.items():
        for stats in day_stats.by_model.values():
            entries.append(
                {
                    "date": date_str,
                    "model_name": stats.model_name,
                    "provider": stats.provider,
                    "input_tokens": stats.input_tokens,
                    "output_tokens": stats.output_tokens,
                    "cached_tokens": stats.cached_tokens,
                    "cache_write_tokens": stats.cache_write_tokens,
                    "cost_usd": stats.cost_usd,
                    "cost_cny": stats.cost_cny,
                }
            )

    return entries


def iter_all_sessions() -> Iterator[tuple[str, Path]]:
    """Iterate over all top-level sessions across all projects.

    Yields (session_id, events_file_path) tuples.
    """
    projects_dir = Path.home() / ".klaude" / "projects"
    if not projects_dir.exists():
        return

    # os.scandir is faster than repeated Path.iterdir/is_dir for large trees.
    with os.scandir(projects_dir) as project_entries:
        for project_entry in project_entries:
            if not project_entry.is_dir():
                continue

            sessions_dir = Path(project_entry.path) / "sessions"
            if not sessions_dir.exists():
                continue

            with os.scandir(sessions_dir) as session_entries:
                for session_entry in session_entries:
                    if not session_entry.is_dir():
                        continue

                    session_dir = Path(session_entry.path)
                    events_file = session_dir / "events.jsonl"
                    meta_file = session_dir / "meta.json"

                    # Skip sub-agent sessions by checking meta.json.
                    if meta_file.exists():
                        try:
                            meta = json.loads(meta_file.read_text(encoding="utf-8"))
                            if meta.get("sub_agent_state") is not None or meta.get("parent_session_id"):
                                continue
                        except (json.JSONDecodeError, OSError):
                            pass

                    if events_file.exists():
                        yield session_dir.name, events_file


def _iter_cost_entries(events_path: Path) -> Iterator[tuple[str, TaskMetadataItem | message.LLMRequestEntry]]:
    """Read billed entries with their ledger dates."""
    try:
        with events_path.open("r", encoding="utf-8") as f:
            for line in f:
                if not line:
                    continue
                try:
                    item = decode_jsonl_line(line)
                except pydantic.ValidationError:
                    continue
                if isinstance(item, TaskMetadataItem) or (
                    isinstance(item, message.LLMRequestEntry) and item.kind == "cache_warm"
                ):
                    date_str = item.created_at.strftime("%Y-%m-%d")
                    yield date_str, item
    except OSError:
        return


def aggregate_all_sessions() -> dict[str, DailyStats]:
    """Aggregate usage stats from all sessions, grouped by date.

    Returns dict mapping date string to DailyStats.
    """
    daily_stats: dict[str, DailyStats] = {}
    cache = _load_cost_cache()
    cache_changed = False

    raw_sessions = cache.get("sessions")
    if isinstance(raw_sessions, dict):
        cache_sessions = cast(dict[str, Any], raw_sessions)
    else:
        cache_sessions = {}
        cache["sessions"] = cache_sessions
        cache_changed = True

    seen_paths: set[str] = set()

    for _session_id, events_path in iter_all_sessions():
        cache_key = str(events_path)
        seen_paths.add(cache_key)
        entry = cache_sessions.get(cache_key)

        if isinstance(entry, dict):
            typed_entry = cast(dict[str, Any], entry)
            if not _is_cache_entry_valid(typed_entry, events_path):
                pass
            elif isinstance(typed_entry.get("entries"), list) and _apply_entries(
                daily_stats, cast(list[dict[str, Any]], typed_entry["entries"])
            ):
                continue

        entries = _aggregate_session_entries(events_path)
        _apply_entries(daily_stats, entries)

        try:
            stat = events_path.stat()
        except OSError:
            continue

        cache_sessions[cache_key] = {
            "mtime_ns": stat.st_mtime_ns,
            "size": stat.st_size,
            "entries": entries,
        }
        cache_changed = True

    stale_paths = [path for path in cache_sessions if path not in seen_paths]
    if stale_paths:
        for path in stale_paths:
            cache_sessions.pop(path, None)
        cache_changed = True

    if cache_changed:
        _save_cost_cache(cache)

    return daily_stats


def format_cost_dual(cost_usd: float, cost_cny: float) -> tuple[str, str]:
    """Format costs for both currencies."""
    usd_str = format_cost(cost_usd if cost_usd > 0 else None, "USD")
    cny_str = format_cost(cost_cny if cost_cny > 0 else None, "CNY")
    return usd_str, cny_str


def format_date_display(date_str: str) -> str:
    """Format date string YYYY-MM-DD to 'YYYY M-D WEEKDAY' for table display."""
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        weekday = dt.strftime("%a").upper()
        return f"{dt.year} {dt.month}-{dt.day} {weekday}"
    except (ValueError, TypeError):
        return date_str


def render_cost_table(daily_stats: dict[str, DailyStats]) -> Table:
    """Render the cost table using rich."""
    config = load_model_display_config()
    configured_providers = (
        frozenset(entry.provider_name.casefold() for entry in config.provider_list) if config else frozenset()
    )
    table = Table(
        title="Usage Statistics",
        show_header=True,
        header_style="bold",
        border_style="bright_black dim",
        padding=(0, 1, 0, 1),
        box=ASCII_HORIZONAL,
    )

    table.add_column("Model", overflow="ellipsis")
    table.add_column("Input", justify="right")
    table.add_column("Cache", justify="right")
    table.add_column("Output", justify="right")
    table.add_column("Total", justify="right")
    table.add_column("USD", justify="right")
    table.add_column("CNY", justify="right")

    sorted_dates = sorted(daily_stats.keys())
    global_by_model: dict[ModelKey, ModelUsageStats] = {}

    def add_stats_row(stats: ModelUsageStats, prefix: str = "", row_style: str = "", *, is_model: bool = False) -> None:
        """Add a single stats row to the table."""
        usd_str, cny_str = format_cost_dual(stats.cost_usd, stats.cost_cny)
        name = stats.model_name
        if is_model and config is not None:
            provider = stats.provider
            base, _, upstream = provider.partition("/")
            is_router_route = (
                bool(upstream) and base.casefold() == "openrouter" and "openrouter" in configured_providers
            )
            # The full name may also identify a custom provider.
            if not (is_router_route and provider.casefold() in configured_providers):
                label = format_model_id_for_display(config, name, provider=base if is_router_route else provider)
                if label and label != name:
                    name = escape(label)
        model_col = f"[bright_black dim]{prefix}[/bright_black dim]{name}" if prefix else name

        def fmt(val: str) -> str:
            return f"[{row_style}]{val}[/{row_style}]" if row_style else val

        table.add_row(
            fmt(model_col),
            fmt(format_tokens(stats.non_cached_input_tokens)),
            fmt(format_tokens(stats.cached_tokens)),
            fmt(format_tokens(stats.output_tokens)),
            fmt(format_tokens(stats.total_tokens)),
            fmt(usd_str),
            fmt(cny_str),
        )

    def render_grouped(
        models: dict[ModelKey, ModelUsageStats],
        show_subtotal: bool = True,
    ) -> None:
        """Render models grouped by provider with tree structure."""
        provider_groups = group_models_by_provider(models)

        for group in provider_groups.values():
            # Top-level provider
            add_stats_row(group.total)

            if group.sub_providers:
                # Has sub-providers: render three-level tree
                sub_list = list(group.sub_providers.values())
                for sub_idx, sub_group in enumerate(sub_list):
                    is_last_sub = sub_idx == len(sub_list) - 1
                    sub_prefix = " ╰─ " if is_last_sub else " ├─ "

                    # Sub-provider row
                    add_stats_row(sub_group.total, prefix=sub_prefix)

                    # Models under sub-provider
                    for model_idx, stats in enumerate(sub_group.models):
                        is_last_model = model_idx == len(sub_group.models) - 1
                        if is_last_sub:
                            model_prefix = "     ╰─ " if is_last_model else "     ├─ "
                        else:
                            model_prefix = " │   ╰─ " if is_last_model else " │   ├─ "
                        add_stats_row(stats, prefix=model_prefix, row_style="dim", is_model=True)
            else:
                # No sub-providers: render two-level tree (direct models)
                for model_idx, stats in enumerate(group.models):
                    is_last_model = model_idx == len(group.models) - 1
                    model_prefix = " ╰─ " if is_last_model else " ├─ "
                    add_stats_row(stats, prefix=model_prefix, row_style="dim", is_model=True)

        if show_subtotal:
            subtotal = ModelUsageStats(model_name="(subtotal)")
            for stats in models.values():
                subtotal.input_tokens += stats.input_tokens
                subtotal.output_tokens += stats.output_tokens
                subtotal.cached_tokens += stats.cached_tokens
                subtotal.cache_write_tokens += stats.cache_write_tokens
                subtotal.cost_usd += stats.cost_usd
                subtotal.cost_cny += stats.cost_cny
            add_stats_row(subtotal, row_style="bold")

    for date_str in sorted_dates:
        day = daily_stats[date_str]

        # Accumulate to global totals
        for model_key, stats in day.by_model.items():
            if model_key not in global_by_model:
                global_by_model[model_key] = ModelUsageStats(model_name=stats.model_name, provider=stats.provider)
            global_by_model[model_key].input_tokens += stats.input_tokens
            global_by_model[model_key].output_tokens += stats.output_tokens
            global_by_model[model_key].cached_tokens += stats.cached_tokens
            global_by_model[model_key].cache_write_tokens += stats.cache_write_tokens
            global_by_model[model_key].cost_usd += stats.cost_usd
            global_by_model[model_key].cost_cny += stats.cost_cny

        table.add_row(f"[cyan]{format_date_display(date_str)}[/cyan]", "", "", "", "", "", "")
        render_grouped(day.by_model)

        if date_str != sorted_dates[-1]:
            table.add_section()

    # Total section
    table.add_section()

    if sorted_dates:
        first_date = format_date_display(sorted_dates[0])
        last_date = format_date_display(sorted_dates[-1])
        if first_date == last_date:
            total_label = f"[bold]Total[/bold]\n[dim]{first_date}[/dim]"
        else:
            total_label = f"[bold]Total[/bold]\n[dim]{first_date} ~[/dim]\n[dim]{last_date}[/dim]"
    else:
        total_label = "[bold]Total[/bold]"

    table.add_row(total_label, "", "", "", "", "", "")
    render_grouped(global_by_model, show_subtotal=False)

    # Grand total
    grand_total = ModelUsageStats(model_name="(total)")
    for stats in global_by_model.values():
        grand_total.input_tokens += stats.input_tokens
        grand_total.output_tokens += stats.output_tokens
        grand_total.cached_tokens += stats.cached_tokens
        grand_total.cache_write_tokens += stats.cache_write_tokens
        grand_total.cost_usd += stats.cost_usd
        grand_total.cost_cny += stats.cost_cny
    add_stats_row(grand_total, row_style="bold")

    return table


def cost_command(
    days: int = typer.Option(7, "--days", "-d", "--recent", help="Limit to last N days"),
    show_all: bool = typer.Option(False, "--all", help="Show all usage data"),
) -> None:
    """Show usage stats"""
    daily_stats = aggregate_all_sessions()

    if not daily_stats:
        typer.echo("No usage data found.")
        raise typer.Exit(0)

    if not show_all:
        cutoff_date = datetime.now() - timedelta(days=days)
        cutoff = cutoff_date.strftime("%Y-%m-%d")
        daily_stats = {k: v for k, v in daily_stats.items() if k >= cutoff}

    if not daily_stats:
        typer.echo(f"No usage data found in the last {days} days.")
        raise typer.Exit(0)

    table = render_cost_table(daily_stats)
    console = Console()
    console.print(table)
