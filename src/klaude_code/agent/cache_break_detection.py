"""Prompt-prefix cache tracking: hit rate computation and break detection.

Consolidates all cache-related step-over-step tracking:
- Cache hit rate: ``cached_tokens[N] / input_tokens[N-1]``, fed to the spinner.
- Cache break detection: alerts when cached tokens drop significantly between
  steps, writes a report file with diagnosis.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime

from klaude_code.const import DEFAULT_DEBUG_LOG_DIR
from klaude_code.llm.input_common import attach_developer_messages
from klaude_code.protocol import llm_param, message
from klaude_code.protocol.models import Usage

_REPORT_DIR = DEFAULT_DEBUG_LOG_DIR / "cache-break-reports"

# --- Break detection thresholds ---
_MIN_TOKEN_DROP = 2_000  # Minimum absolute drop to flag
_DROP_RATIO = 0.05  # Minimum relative drop (5%)
_TTL_5MIN_S = 5 * 60
_TTL_1HOUR_S = 60 * 60


def _hash(data: object) -> str:
    raw = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


@dataclass
class _Snapshot:
    system_hash: str | None
    tools_hash: str | None
    model_name: str
    system_chars: int | None
    tool_names: list[str] | None
    message_hashes: tuple[str, ...] | None = None
    request_image_hashes: tuple[str, ...] | None = None


def _message_hashes(messages: list[message.Message]) -> tuple[str, ...]:
    hashes: list[str] = []
    for msg, attachment in attach_developer_messages(messages):
        payload = msg.model_dump(
            include={"role", "parts", "phase", "call_id", "status", "output_text"},
            exclude={"parts": {"__all__": {"duration_s", "byte_size", "source_file_path"}}},
            exclude_none=True,
        )
        payload["attachment"] = (
            attachment.prefix_text,
            attachment.text,
            [
                image.model_dump(exclude={"byte_size", "source_file_path"}, exclude_none=True)
                for image in attachment.images
            ],
        )
        hashes.append(_hash(payload))
    return tuple(hashes)


def _make_snapshot(
    system_prompt: str | None,
    tools: list[llm_param.ToolSchema],
    model_name: str,
    messages: list[message.Message] | None,
) -> _Snapshot:
    system_str = system_prompt or ""
    tool_dicts = [tool.model_dump(exclude_none=True) for tool in tools]
    return _Snapshot(
        system_hash=_hash(system_str),
        tools_hash=_hash(tool_dicts),
        model_name=model_name,
        system_chars=len(system_str),
        tool_names=[tool.name for tool in tools],
        message_hashes=None if messages is None else _message_hashes(messages),
    )


def _message_prefix_change(previous: _Snapshot, current: _Snapshot) -> str | None:
    before, after = previous.message_hashes, current.message_hashes
    if before is not None and after is not None and before != after[: len(before)]:
        first_change = next(
            (index for index, (old, new) in enumerate(zip(before, after, strict=False)) if old != new), len(after)
        )
        return f"message prefix changed (first difference at message {first_change + 1}, {len(before)} -> {len(after)} messages)"
    old_images, new_images = previous.request_image_hashes, current.request_image_hashes
    if old_images is not None and new_images is not None and old_images != new_images[: len(old_images)]:
        return "message prefix changed (request images changed)"
    return None


@dataclass
class CacheBreakReport:
    reason: str
    call_number: int
    prev_cached_tokens: int
    curr_cached_tokens: int
    token_drop: int
    time_gap_s: float | None
    prev_snapshot: _Snapshot
    curr_snapshot: _Snapshot

    @property
    def compact_summary(self) -> str:
        return f"Prompt cache break detected: {self.reason}"

    @property
    def summary(self) -> str:
        return (
            f"{self.compact_summary}\nCached tokens: {self.prev_cached_tokens:,} -> {self.curr_cached_tokens:,} "
            f"(drop: {self.token_drop:,})"
        )

    def format_message(self, report_path: str | None = None) -> str:
        """Build the user-facing cache break message shown in the terminal."""

        if report_path is None:
            return self.summary
        return f"{self.summary}\nReport: {report_path}"

    def write_report(self) -> str:
        """Write a detailed report file and return its path as a string."""
        _REPORT_DIR.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d-%H%M%S")
        uid = uuid.uuid4().hex[:8]
        path = _REPORT_DIR / f"cache-break-{ts}-{uid}.txt"

        lines = [
            "Prompt Cache Break Report",
            "========================",
            f"Time: {datetime.now().isoformat()}",
            f"Step: #{self.call_number}",
            "",
            "## Summary",
            f"Reason: {self.reason}",
            f"Cached tokens: {self.prev_cached_tokens:,} -> {self.curr_cached_tokens:,} (drop: {self.token_drop:,})",
            f"Time since last call: {self.time_gap_s:.1f}s" if self.time_gap_s else "Time since last call: N/A",
            "",
            "## Previous State",
            f"Model: {self.prev_snapshot.model_name}",
            f"System prompt hash: {self.prev_snapshot.system_hash or 'unavailable'}",
            (
                f"System prompt length: {self.prev_snapshot.system_chars:,} chars"
                if self.prev_snapshot.system_chars is not None
                else "System prompt length: unavailable"
            ),
            f"Tools hash: {self.prev_snapshot.tools_hash or 'unavailable'}",
            (
                f"Tools ({len(self.prev_snapshot.tool_names)}): {', '.join(self.prev_snapshot.tool_names)}"
                if self.prev_snapshot.tool_names is not None
                else "Tools: unavailable"
            ),
            "",
            "## Current State",
            f"Model: {self.curr_snapshot.model_name}",
            f"System prompt hash: {self.curr_snapshot.system_hash}",
            (
                f"System prompt length: {self.curr_snapshot.system_chars:,} chars"
                if self.curr_snapshot.system_chars is not None
                else "System prompt length: unavailable"
            ),
            f"Tools hash: {self.curr_snapshot.tools_hash}",
            (
                f"Tools ({len(self.curr_snapshot.tool_names)}): {', '.join(self.curr_snapshot.tool_names)}"
                if self.curr_snapshot.tool_names is not None
                else "Tools: unavailable"
            ),
            "",
            "## Diff",
        ]

        if self.prev_snapshot.system_hash is None:
            lines.append("Previous system prompt unavailable")
        elif self.prev_snapshot.system_hash != self.curr_snapshot.system_hash:
            lines.append("System prompt content changed (hashes differ)")
        else:
            lines.append("System prompt content unchanged")

        if self.prev_snapshot.tools_hash is None:
            lines.append("Previous tools unavailable")
        elif self.prev_snapshot.tools_hash != self.curr_snapshot.tools_hash:
            prev_set = set(self.prev_snapshot.tool_names or [])
            curr_set = set(self.curr_snapshot.tool_names or [])
            added = sorted(curr_set - prev_set)
            removed = sorted(prev_set - curr_set)
            if added:
                lines.append(f"Tools added: {', '.join(added)}")
            if removed:
                lines.append(f"Tools removed: {', '.join(removed)}")
            if not added and not removed:
                lines.append("Tool set unchanged but schema/description changed")
        else:
            lines.append("Tools unchanged")

        prefix_change = _message_prefix_change(self.prev_snapshot, self.curr_snapshot)
        if prefix_change is not None:
            lines.append(prefix_change)

        path.write_text("\n".join(lines) + "\n")
        return str(path)


class CacheTracker:
    """Tracks prompt-prefix cache across steps.

    Owned by ``MetadataAccumulator``; handles both the per-step hit rate
    (for the spinner) and cache-break detection (for the error alert).
    """

    def __init__(self) -> None:
        # --- hit rate state ---
        self._prev_step_input_tokens: int = 0
        self._hit_rate_sum: float = 0.0
        self._hit_rate_count: int = 0
        self.last_hit_rate: float | None = None
        self.last_cached_tokens: int = 0
        self.last_prev_input_tokens: int = 0

        # --- break detection state ---
        self._prev_snapshot: _Snapshot | None = None
        self._prev_cached_tokens: int | None = None
        self._prev_call_time: float | None = None
        self._call_count: int = 0
        self._pending_snapshot: _Snapshot | None = None

    # -- public: called by MetadataAccumulator ---------------------

    @property
    def prev_step_input_tokens(self) -> int:
        """Input token count from the most recent successful step (for first-token timeout)."""
        return self._prev_step_input_tokens

    @property
    def avg_hit_rate(self) -> float | None:
        """Average cache hit rate across all steps (for task metadata)."""
        return self._hit_rate_sum / self._hit_rate_count if self._hit_rate_count > 0 else None

    def record_pre_call_state(
        self,
        system_prompt: str | None,
        tools: list[llm_param.ToolSchema],
        model_name: str,
        messages: list[message.Message] | None = None,
    ) -> None:
        """Snapshot prompt/tool state before each LLM call (phase 1 of break detection)."""
        self._pending_snapshot = _make_snapshot(system_prompt, tools, model_name, messages)
        self._call_count += 1

    def record_request_image_hashes(self, hashes: tuple[str, ...] | None) -> None:
        if self._pending_snapshot is not None:
            self._pending_snapshot.request_image_hashes = hashes

    def restore_previous_usage(self, usage: Usage | None) -> None:
        """Restore the previous request baseline persisted in the session."""
        if usage is None:
            return
        prompt_tokens = usage.normalized_input_tokens
        if prompt_tokens <= 0:
            return
        self._prev_step_input_tokens = prompt_tokens
        self._prev_cached_tokens = usage.cached_tokens
        self._prev_call_time = usage.created_at.timestamp()
        self._prev_snapshot = _Snapshot(
            system_hash=None,
            tools_hash=None,
            model_name=usage.model_name,
            system_chars=None,
            tool_names=None,
        )

    def update(self, usage: Usage) -> CacheBreakReport | None:
        """Process a step's usage: compute hit rate and check for cache break.

        Returns a ``CacheBreakReport`` if a break is detected, ``None`` otherwise.
        """
        prompt_tokens = usage.normalized_input_tokens
        if prompt_tokens <= 0:
            # Missing prompt usage is not evidence of a cache miss.
            self.last_hit_rate = None
            self.last_cached_tokens = 0
            self.last_prev_input_tokens = 0
            self._pending_snapshot = None
            return None

        # --- hit rate ---
        if self._prev_step_input_tokens > 0:
            hit_rate = max(0.0, min(1.0, usage.cached_tokens / self._prev_step_input_tokens))
            self._hit_rate_sum += hit_rate
            self._hit_rate_count += 1
            self.last_hit_rate = hit_rate
            self.last_cached_tokens = usage.cached_tokens
            self.last_prev_input_tokens = self._prev_step_input_tokens
        else:
            self.last_hit_rate = None
            self.last_cached_tokens = 0
            self.last_prev_input_tokens = 0

        # Use the larger value as denominator baseline so cache hit rate remains
        # stable across providers with different usage field semantics.
        self._prev_step_input_tokens = prompt_tokens

        return self._check_break(usage.cached_tokens)

    def notify_compaction(self) -> None:
        """Reset cache baselines after an expected context change."""
        self._prev_step_input_tokens = 0
        self.last_hit_rate = None
        self.last_cached_tokens = 0
        self.last_prev_input_tokens = 0
        self._prev_cached_tokens = None
        self._prev_snapshot = None
        self._prev_call_time = None

    # -- private ---------------------------------------------------

    def _check_break(self, cached_tokens: int) -> CacheBreakReport | None:
        snapshot = self._pending_snapshot
        if snapshot is None:
            return None

        now = time.time()
        prev_cached = self._prev_cached_tokens
        prev_snapshot = self._prev_snapshot
        prev_time = self._prev_call_time

        # Update baseline
        self._prev_cached_tokens = cached_tokens
        self._prev_snapshot = snapshot
        self._prev_call_time = now
        self._pending_snapshot = None

        # First call: no baseline
        if prev_cached is None or prev_snapshot is None:
            return None

        token_drop = prev_cached - cached_tokens
        if token_drop < _MIN_TOKEN_DROP:
            return None
        if cached_tokens >= prev_cached * (1 - _DROP_RATIO):
            return None

        # Diagnose cause
        changes: list[str] = []
        if prev_snapshot.model_name and snapshot.model_name != prev_snapshot.model_name:
            changes.append(f"model changed ({prev_snapshot.model_name} -> {snapshot.model_name})")
        if prev_snapshot.system_hash is not None and snapshot.system_hash != prev_snapshot.system_hash:
            assert snapshot.system_chars is not None
            assert prev_snapshot.system_chars is not None
            delta = snapshot.system_chars - prev_snapshot.system_chars
            sign = "+" if delta >= 0 else ""
            changes.append(f"system prompt changed ({sign}{delta} chars)")
        if prev_snapshot.tools_hash is not None and snapshot.tools_hash != prev_snapshot.tools_hash:
            prev_set = set(prev_snapshot.tool_names or [])
            curr_set = set(snapshot.tool_names or [])
            added = curr_set - prev_set
            removed = prev_set - curr_set
            if added or removed:
                changes.append(f"tools changed (+{len(added)}/-{len(removed)})")
            else:
                changes.append("tool schema changed (same tool set)")
        prefix_change = _message_prefix_change(prev_snapshot, snapshot)
        if prefix_change is not None:
            changes.append(prefix_change)

        time_gap = max(0.0, now - prev_time) if prev_time is not None else None
        if not changes and time_gap is not None:
            prompt_state = (
                "prompt unchanged" if prev_snapshot.system_hash is not None else "prior prompt state unavailable"
            )
            if time_gap > _TTL_1HOUR_S:
                changes.append(f"possible 1h TTL expiry ({prompt_state})")
            elif time_gap > _TTL_5MIN_S:
                changes.append(f"possible 5min TTL expiry ({prompt_state})")
            else:
                changes.append(f"likely server-side ({prompt_state}, <5min gap)")

        reason = ", ".join(changes) if changes else "unknown cause"
        return CacheBreakReport(
            reason=reason,
            call_number=self._call_count,
            prev_cached_tokens=prev_cached,
            curr_cached_tokens=cached_tokens,
            token_drop=token_drop,
            time_gap_s=time_gap,
            prev_snapshot=prev_snapshot,
            curr_snapshot=snapshot,
        )


# --- Session-level cache waste accounting (Pi cache-stats inspired) ---
_WASTE_NOISE_FLOOR_TOKENS = 1_024


@dataclass(frozen=True)
class CacheWasteStats:
    """Cumulative session cache-miss tokens and estimated dollar waste."""

    missed_tokens: int = 0
    missed_cost: float = 0.0
    miss_count: int = 0
    currency: str = "USD"


def _estimate_missed_cost(
    usage: Usage,
    missed_tokens: int,
    *,
    fallback_cached_rate: float | None = None,
) -> float:
    """Estimate extra cost paid for ``missed_tokens`` over the cached read rate."""
    if missed_tokens <= 0:
        return 0.0
    non_cached_tokens = max(0, usage.input_tokens - usage.cached_tokens - usage.cache_write_tokens)
    paid_non_cached_tokens = non_cached_tokens + usage.cache_write_tokens
    if paid_non_cached_tokens <= 0:
        return 0.0
    paid_cost = (usage.input_cost or 0.0) + (usage.cache_write_cost or 0.0)
    if paid_cost <= 0.0:
        return 0.0
    effective_miss_rate = paid_cost / paid_non_cached_tokens
    if usage.cache_read_cost is not None and usage.cached_tokens > 0:
        cached_rate: float | None = usage.cache_read_cost / usage.cached_tokens
    else:
        cached_rate = fallback_cached_rate
    if cached_rate is None:
        return 0.0
    delta_rate = max(0.0, effective_miss_rate - cached_rate)
    return missed_tokens * delta_rate


def compute_cache_waste(history: list[message.HistoryEvent]) -> CacheWasteStats:
    """Compute cumulative cache-miss tokens and cost across a session history.

    Resets baseline at compaction boundaries and model/provider switches, and refreshes
    baseline when standalone cache-warm requests occur.
    """
    prev_prompt_tokens = 0
    prev_model_key: tuple[str, str | None] | None = None
    known_cached_rates: dict[tuple[str, str | None], float] = {}
    total_missed_tokens = 0
    total_missed_cost = 0.0
    miss_count = 0
    currencies: set[str] = set()

    for event in history:
        if isinstance(event, message.CompactionEntry):
            prev_prompt_tokens = 0
            continue
        if isinstance(event, message.LLMRequestEntry) and event.kind == "cache_warm" and event.usage is not None:
            prompt_tokens = event.usage.normalized_input_tokens
            if prompt_tokens > 0:
                prev_prompt_tokens = prompt_tokens
                prev_model_key = (
                    event.usage.model_name or event.model or "",
                    event.usage.provider or event.provider,
                )
            continue
        if not isinstance(event, message.AssistantMessage) or event.usage is None:
            continue

        usage = event.usage
        prompt_tokens = usage.normalized_input_tokens
        if prompt_tokens <= 0:
            continue

        model_key = (usage.model_name, usage.provider)
        if usage.cache_read_cost is not None and usage.cached_tokens > 0:
            known_cached_rates[model_key] = usage.cache_read_cost / usage.cached_tokens

        if prev_model_key is not None and model_key != prev_model_key:
            prev_prompt_tokens = 0

        if prev_prompt_tokens > 0:
            expected_cacheable = min(prev_prompt_tokens, prompt_tokens)
            missed = expected_cacheable - usage.cached_tokens
            if missed >= _WASTE_NOISE_FLOOR_TOKENS:
                total_missed_tokens += missed
                total_missed_cost += _estimate_missed_cost(
                    usage,
                    missed,
                    fallback_cached_rate=known_cached_rates.get(model_key),
                )
                miss_count += 1
                currencies.add(usage.currency)

        prev_prompt_tokens = prompt_tokens
        prev_model_key = model_key

    currency = next(iter(currencies)) if len(currencies) == 1 else "USD"
    return CacheWasteStats(
        missed_tokens=total_missed_tokens,
        missed_cost=total_missed_cost if len(currencies) <= 1 else 0.0,
        miss_count=miss_count,
        currency=currency,
    )
