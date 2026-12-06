"""Two-phase background cross-session memory consolidation with citation feedback.

Inspired by Codex's memories pipeline:
- Phase 1: Extract structured raw_memory + rollout_summary from completed root
  sessions using the canonical session JSONL codec (No-Op gate + pre-LLM secret
  redaction + tail-preserving bounded transcript).
- Phase 2: Consolidate ranked active memories into progressive-disclosure files
  (`memory_summary.md` <= 2500 tokens + full `MEMORY.md`), skipping when the
  deterministic input fingerprint + index baseline are unchanged, and re-verifying
  freshness inside the lock before atomic replacement.
- Read/Citation loop: Parse `<oai-mem-citation>` blocks in assistant responses
  to increment `usage_count` and refresh `last_usage` for retention ranking.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import time
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import uuid4

from filelock import FileLock
from pydantic import BaseModel, Field

from klaude_code.agent.llm_request import LLMRequestLog, request_auxiliary_text
from klaude_code.agent.token_estimate import estimate_text_tokens
from klaude_code.const import ProjectPaths
from klaude_code.llm import LLMClientABC
from klaude_code.log import DebugType, log_debug
from klaude_code.prompts.memory_consolidation import (
    PHASE1_EXTRACTION_SYSTEM_PROMPT,
    PHASE2_CONSOLIDATION_SYSTEM_PROMPT,
)
from klaude_code.protocol import llm_param, message
from klaude_code.session.codec import decode_jsonl_line
from klaude_code.session.history import scan_history
from klaude_code.session.meta import has_queued_input

MEMORY_SUMMARY_FILE = "memory_summary.md"
MEMORY_SUMMARY_MAX_TOKENS = 2_500
MEMORY_SUMMARY_MAX_CHARS = 10_000
_MEMORY_SCHEMA_VERSION = 2
_PHASE1_MAX_SESSIONS_PER_RUN = 8
_PHASE1_MAX_TRANSCRIPT_CHARS = 24_000
_PHASE2_MAX_ACTIVE_MEMORIES = 40
_MAX_UNUSED_DAYS = 60

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (re.compile(r"\b(?:sk|rk|pk)-(?:proj-|live-|test-)?[A-Za-z0-9_-]{20,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}\b"), "Bearer [REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "[REDACTED_JWT]"),
)

_CITATION_BLOCK_RE = re.compile(r"<oai-mem-citation>(.*?)</oai-mem-citation>", re.DOTALL | re.IGNORECASE)
_ROLLOUT_ID_RE = re.compile(r"<rollout_ids?>(.*?)</rollout_ids?>", re.DOTALL | re.IGNORECASE)
_JSON_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)\s*```", re.IGNORECASE)


class _CorruptMemoryStateError(RuntimeError):
    """Raised when an existing consolidation state file cannot be read or parsed."""


class ExtractedSessionMemory(BaseModel):
    session_id: str
    source_updated_at: float
    generated_at: float
    # Default to 1 when deserializing legacy v1 records that lacked this field so empty v1 records re-extract.
    schema_version: int = 1
    work_dir: str = ""
    raw_memory: str = ""
    rollout_summary: str = ""
    rollout_slug: str = ""
    usage_count: int = 0
    last_usage: float = 0.0


class MemoryConsolidationState(BaseModel):
    version: int = _MEMORY_SCHEMA_VERSION
    work_dir: str = ""
    sessions: dict[str, ExtractedSessionMemory] = Field(default_factory=dict)
    last_phase2_fingerprint: str | None = None
    last_phase2_index_sha: str | None = None
    last_phase2_at: float | None = None


def redact_secrets(text: str) -> str:
    """Strip common API keys, tokens, JWTs, and private keys before sending or persisting memory."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def trim_memory_summary_to_token_budget(text: str, *, max_tokens: int = MEMORY_SUMMARY_MAX_TOKENS) -> str:
    """Trim ``text`` on a line/character boundary so estimated tokens stay within ``max_tokens``."""
    cleaned = text.strip()
    if not cleaned:
        return ""
    if estimate_text_tokens(cleaned) <= max_tokens and len(cleaned) <= MEMORY_SUMMARY_MAX_CHARS:
        return cleaned
    # Binary-search the longest prefix within both token and char budgets.
    lo = 0
    hi = min(len(cleaned), MEMORY_SUMMARY_MAX_CHARS)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if estimate_text_tokens(cleaned[:mid]) <= max_tokens:
            lo = mid
        else:
            hi = mid - 1
    trimmed = cleaned[:lo].rstrip()
    return trimmed


def parse_memory_citations(text: str) -> list[str]:
    """Extract cited session/rollout IDs from `<oai-mem-citation>` blocks."""
    cited: list[str] = []
    seen: set[str] = set()
    for block in _CITATION_BLOCK_RE.findall(text):
        id_sections = _ROLLOUT_ID_RE.findall(block) or [block]
        for section in id_sections:
            for token in re.findall(r"[A-Za-z0-9_-]{6,64}", section):
                if token in {"rollout_id", "rollout_ids", "citation_entries", "entry"}:
                    continue
                if token not in seen:
                    seen.add(token)
                    cited.append(token)
    return cited


def _state_file(memory_dir: Path) -> Path:
    return memory_dir / "consolidation_state.json"


def _lock_file(memory_dir: Path) -> Path:
    return memory_dir / ".consolidation.lock"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_text_and_sha(path: Path) -> tuple[str, str]:
    if not path.is_file():
        return "", ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return "", ""
    return text, _sha256_text(text)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(path)
    finally:
        if tmp.exists():
            with contextlib.suppress(OSError):
                tmp.unlink()


def _load_state(memory_dir: Path) -> MemoryConsolidationState:
    path = _state_file(memory_dir)
    if not path.is_file():
        return MemoryConsolidationState()
    try:
        return MemoryConsolidationState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _CorruptMemoryStateError(f"Refusing to overwrite unreadable memory state at {path}: {exc}") from exc


def _save_state(memory_dir: Path, state: MemoryConsolidationState) -> None:
    _atomic_write_text(_state_file(memory_dir), state.model_dump_json(indent=2))


def resolve_memory_store_dir(work_dir: Path) -> Path:
    """Return the consolidation memory directory isolated against ProjectPaths key collisions."""
    base_dir = ProjectPaths.for_work_dir(work_dir).memory_dir
    canonical = str(work_dir.resolve())
    state_path = _state_file(base_dir)
    if state_path.is_file():
        try:
            existing = MemoryConsolidationState.model_validate_json(state_path.read_text(encoding="utf-8"))
            if existing.work_dir and existing.work_dir != canonical:
                digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]
                return base_dir / f"ws_{digest}"
        except (OSError, ValueError):
            pass
    return base_dir


def record_memory_citations(work_dir: Path, assistant_text: str) -> int:
    """Increment usage_count and last_usage for any cited memories in ``assistant_text``."""
    cited_ids = parse_memory_citations(assistant_text)
    if not cited_ids:
        return 0
    memory_dir = resolve_memory_store_dir(work_dir)
    if not _state_file(memory_dir).is_file():
        return 0
    memory_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    updated = 0
    try:
        with FileLock(str(_lock_file(memory_dir)), timeout=5):
            state = _load_state(memory_dir)
            for sid in cited_ids:
                rec = state.sessions.get(sid)
                if rec is not None:
                    rec.usage_count += 1
                    rec.last_usage = now
                    updated += 1
            if updated:
                _save_state(memory_dir, state)
    except Exception as exc:
        log_debug(f"[Memory Citations] failed to record citations: {exc}", debug_type=DebugType.EXECUTION)
        return 0
    return updated


def _parse_json_object(raw_text: str) -> dict[str, Any] | None:
    candidate = raw_text.strip()
    fence = _JSON_FENCE_RE.search(candidate)
    if fence:
        candidate = fence.group(1).strip()
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start != -1 and end > start:
            try:
                parsed = json.loads(candidate[start : end + 1])
                return parsed if isinstance(parsed, dict) else None
            except ValueError:
                return None
    return None


def _serialize_session_events_for_phase1(events_file: Path) -> str:
    """Decode persisted session JSONL via the canonical codec and return a redacted tail-preserving transcript."""
    if not events_file.is_file():
        return ""

    raw_rows: list[tuple[int, message.HistoryEvent | None]] = []
    try:
        with events_file.open("r", encoding="utf-8", errors="replace") as fh:
            for line_index, line in enumerate(fh):
                if not line.strip():
                    continue
                raw_rows.append((line_index, decode_jsonl_line(line)))
    except OSError:
        return ""

    if not raw_rows:
        return ""

    # Apply rewind/retract markers so withdrawn messages are excluded from extraction.
    rebuilt = scan_history(raw_rows).active

    chunks: list[str] = []
    for item in rebuilt:
        if isinstance(item, message.UserMessage):
            if item.source in {"shell_completion", "task_completion", "peer_message", "system_continuation"}:
                continue
            text = message.join_text_parts(item.parts).strip()
            if not text:
                continue
            role = "user"
        elif isinstance(item, message.AssistantMessage):
            text = message.join_text_parts(item.parts).strip()
            if not text:
                continue
            role = "assistant"
        else:
            continue

        # Redact secrets BEFORE truncation and BEFORE sending to any LLM.
        safe_text = redact_secrets(text)
        chunk = f"[{role}]: {safe_text}"
        if len(chunk) > 2000:
            chunk = chunk[:2000] + "…"
        chunks.append(chunk)

    if not chunks:
        return ""

    # Preserve the latest complete turns within the character budget so late-session corrections are captured.
    kept: deque[str] = deque()
    total_chars = 0
    for chunk in reversed(chunks):
        added = len(chunk) + (2 if kept else 0)
        if kept and total_chars + added > _PHASE1_MAX_TRANSCRIPT_CHARS:
            break
        kept.appendleft(chunk)
        total_chars += added
    return "\n\n".join(kept)


def _select_active_memories(
    state: MemoryConsolidationState,
    *,
    canonical_work_dir: str | None = None,
    now: float | None = None,
    max_unused_days: int = _MAX_UNUSED_DAYS,
    limit: int = _PHASE2_MAX_ACTIVE_MEMORIES,
) -> list[ExtractedSessionMemory]:
    """Rank durable memories by usage_count DESC, last_usage DESC, generated_at DESC and prune stale ones."""
    ts = time.time() if now is None else now
    cutoff = ts - max_unused_days * 86400
    eligible = [
        rec
        for rec in state.sessions.values()
        if rec.raw_memory.strip()
        and max(rec.last_usage, rec.generated_at) >= cutoff
        and (not canonical_work_dir or not rec.work_dir or rec.work_dir == canonical_work_dir)
    ]
    eligible.sort(key=lambda r: (-r.usage_count, -r.last_usage, -r.generated_at, r.session_id))
    return eligible[:limit]


def _phase2_fingerprint(memories: Sequence[ExtractedSessionMemory]) -> str:
    """Stable hash sorted by session_id so ranking jitter does not trigger redundant Phase 2 runs."""
    canonical = [
        {"id": m.session_id, "raw": m.raw_memory, "sum": m.rollout_summary}
        for m in sorted(memories, key=lambda item: item.session_id)
    ]
    return hashlib.sha256(json.dumps(canonical, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def _is_candidate_root_session(
    session_dir: Path,
    *,
    canonical_work_dir: str,
    exclude_session_id: str | None,
) -> tuple[bool, float, Path | None]:
    """Return ``(eligible, updated_at, events_file)`` for a completed root session in ``canonical_work_dir``."""
    if not session_dir.is_dir():
        return False, 0.0, None
    sid = session_dir.name
    if sid == exclude_session_id:
        return False, 0.0, None
    meta_file = session_dir / "meta.json"
    events_file = session_dir / "events.jsonl"
    if not meta_file.is_file() or not events_file.is_file():
        return False, 0.0, None
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        if not isinstance(meta, dict):
            return False, 0.0, None
        # Skip sub-agent sessions.
        if meta.get("parent_session_id") or meta.get("sub_agent_state"):
            return False, 0.0, None
        # Prevent cross-project collisions when ProjectPaths encodes distinct paths identically.
        meta_work_dir = meta.get("work_dir")
        if isinstance(meta_work_dir, str) and meta_work_dir:
            try:
                if str(Path(meta_work_dir).resolve()) != canonical_work_dir:
                    return False, 0.0, None
            except OSError:
                return False, 0.0, None
        # Skip sessions that still have an active turn or any queued inputs (incl. headless_queued_turn).
        runtime = meta.get("runtime")
        if isinstance(runtime, dict) and runtime.get("active_turn"):
            return False, 0.0, None
        if has_queued_input(meta):
            return False, 0.0, None
        updated_at = float(meta.get("updated_at", events_file.stat().st_mtime))
    except (OSError, ValueError):
        return False, 0.0, None
    return True, updated_at, events_file


def _needs_phase1_extraction(existing: ExtractedSessionMemory | None, updated_at: float) -> bool:
    if existing is None:
        return True
    if existing.source_updated_at < updated_at:
        return True
    # Re-extract v1 empty records created before canonical JSONL codec decoding.
    return existing.schema_version < _MEMORY_SCHEMA_VERSION and not existing.raw_memory.strip()


def _scan_phase1_candidates(
    work_dir: Path,
    state: MemoryConsolidationState,
    *,
    exclude_session_id: str | None = None,
) -> list[tuple[float, str, Path]]:
    paths = ProjectPaths.for_work_dir(work_dir)
    if not paths.sessions_dir.is_dir():
        return []
    canonical_work_dir = str(work_dir.resolve())
    candidates: list[tuple[float, str, Path]] = []
    for session_dir in paths.sessions_dir.iterdir():
        eligible, updated_at, events_file = _is_candidate_root_session(
            session_dir,
            canonical_work_dir=canonical_work_dir,
            exclude_session_id=exclude_session_id,
        )
        if not eligible or events_file is None:
            continue
        sid = session_dir.name
        if not _needs_phase1_extraction(state.sessions.get(sid), updated_at):
            continue
        candidates.append((updated_at, sid, events_file))
    candidates.sort(key=lambda item: -item[0])
    return candidates


def has_pending_memory_work(work_dir: Path, *, exclude_session_id: str | None = None) -> bool:
    """Fast local check for whether Phase 1 or Phase 2 background memory work is pending."""
    if os.environ.get("KLAUDE_BACKGROUND_MEMORY", "1") == "0":
        return False
    paths = ProjectPaths.for_work_dir(work_dir)
    if not paths.sessions_dir.is_dir():
        return False
    memory_dir = resolve_memory_store_dir(work_dir)
    canonical_work_dir = str(work_dir.resolve())
    try:
        state = _load_state(memory_dir)
    except _CorruptMemoryStateError as exc:
        log_debug(f"[Memory Consolidation] {exc}", debug_type=DebugType.EXECUTION)
        return False

    if _scan_phase1_candidates(work_dir, state, exclude_session_id=exclude_session_id):
        return True

    summary_path = memory_dir / MEMORY_SUMMARY_FILE
    index_path = memory_dir / "MEMORY.md"
    active = _select_active_memories(state, canonical_work_dir=canonical_work_dir)
    if not active:
        # Pending cleanup if a previously published summary now has zero active memories.
        return bool(state.last_phase2_fingerprint) and summary_path.is_file()

    _, index_sha = _read_text_and_sha(index_path)
    return (
        state.last_phase2_fingerprint != _phase2_fingerprint(active)
        or (state.last_phase2_index_sha is not None and state.last_phase2_index_sha != index_sha)
        or not summary_path.is_file()
        or not index_path.is_file()
    )


async def run_phase1_extraction(
    *,
    work_dir: Path,
    llm_client: LLMClientABC,
    exclude_session_id: str | None = None,
    max_sessions: int = _PHASE1_MAX_SESSIONS_PER_RUN,
) -> int:
    """Extract durable memories from unextracted completed root sessions."""
    paths = ProjectPaths.for_work_dir(work_dir)
    if not paths.sessions_dir.is_dir():
        return 0
    memory_dir = resolve_memory_store_dir(work_dir)
    canonical_work_dir = str(work_dir.resolve())
    memory_dir.mkdir(parents=True, exist_ok=True)

    def _load_candidates() -> list[tuple[float, str, Path]]:
        with FileLock(str(_lock_file(memory_dir)), timeout=5):
            state = _load_state(memory_dir)
        return _scan_phase1_candidates(work_dir, state, exclude_session_id=exclude_session_id)

    try:
        candidates = await asyncio.to_thread(_load_candidates)
    except _CorruptMemoryStateError as exc:
        log_debug(f"[Memory Phase 1] {exc}", debug_type=DebugType.EXECUTION)
        return 0

    extracted_count = 0
    request_log = LLMRequestLog()

    for updated_at, sid, events_file in candidates[:max_sessions]:
        session_dir = events_file.parent
        transcript = await asyncio.to_thread(_serialize_session_events_for_phase1, events_file)
        if len(transcript) < 200:
            # Too short to contain meaningful cross-session memory; re-verify source freshness under lock before marking no-op.
            def _mark_noop(
                target_sid: str = sid,
                target_updated_at: float = updated_at,
                target_dir: Path = session_dir,
            ) -> None:
                with FileLock(str(_lock_file(memory_dir)), timeout=5):
                    still_ok, live_updated_at, _ = _is_candidate_root_session(
                        target_dir,
                        canonical_work_dir=canonical_work_dir,
                        exclude_session_id=exclude_session_id,
                    )
                    if not still_ok or live_updated_at != target_updated_at:
                        return
                    live_state = _load_state(memory_dir)
                    if not live_state.work_dir:
                        live_state.work_dir = canonical_work_dir
                    prev = live_state.sessions.get(target_sid)
                    if prev is not None and prev.source_updated_at > target_updated_at:
                        return
                    live_state.sessions[target_sid] = ExtractedSessionMemory(
                        session_id=target_sid,
                        source_updated_at=target_updated_at,
                        generated_at=time.time(),
                        schema_version=_MEMORY_SCHEMA_VERSION,
                        work_dir=canonical_work_dir,
                    )
                    _save_state(memory_dir, live_state)

            await asyncio.to_thread(_mark_noop)
            continue

        # Re-check source session is still idle & unchanged right before invoking LLM.
        still_eligible, pre_updated_at, _ = await asyncio.to_thread(
            _is_candidate_root_session,
            session_dir,
            canonical_work_dir=canonical_work_dir,
            exclude_session_id=exclude_session_id,
        )
        if not still_eligible or pre_updated_at != updated_at:
            continue

        call_param = llm_param.LLMCallParameter(
            input=[
                message.UserMessage(parts=[message.TextPart(text=f'<session id="{sid}">\n{transcript}\n</session>')])
            ],
            system=PHASE1_EXTRACTION_SYSTEM_PROMPT,
            session_id=f"memory-p1-{sid}",
            max_tokens=1500,
            effort="low",
        )
        try:
            output = await request_auxiliary_text(
                call_param,
                llm_client,
                request_log,
                kind="memory",
                label="phase1_extract",
            )
            parsed = _parse_json_object(output.text)
            if parsed is None:
                continue
            raw_mem_val = parsed.get("raw_memory")
            summary_val = parsed.get("rollout_summary")
            slug_val = parsed.get("rollout_slug")
            raw_mem = redact_secrets(raw_mem_val.strip()) if isinstance(raw_mem_val, str) else ""
            summary = redact_secrets(summary_val.strip()) if isinstance(summary_val, str) else ""
            slug_redacted = redact_secrets(slug_val.strip()) if isinstance(slug_val, str) else ""
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", slug_redacted).strip("-")[:48]
        except Exception as exc:
            log_debug(f"[Memory Phase 1] failed for {sid}: {exc}", debug_type=DebugType.EXECUTION)
            continue

        now = time.time()

        def _commit_phase1(
            target_sid: str = sid,
            target_updated_at: float = updated_at,
            target_dir: Path = session_dir,
            target_raw: str = raw_mem,
            target_summary: str = summary,
            target_slug: str = slug,
            target_now: float = now,
        ) -> bool:
            with FileLock(str(_lock_file(memory_dir)), timeout=5):
                # Re-verify source session did not change or become active during LLM call.
                still_ok, live_updated_at, _ = _is_candidate_root_session(
                    target_dir,
                    canonical_work_dir=canonical_work_dir,
                    exclude_session_id=exclude_session_id,
                )
                if not still_ok or live_updated_at != target_updated_at:
                    return False
                live_state = _load_state(memory_dir)
                if not live_state.work_dir:
                    live_state.work_dir = canonical_work_dir
                prev = live_state.sessions.get(target_sid)
                if prev is not None and prev.source_updated_at > target_updated_at:
                    return False
                if target_summary:
                    summaries_dir = memory_dir / "rollout_summaries"
                    _atomic_write_text(summaries_dir / f"{target_sid}.md", target_summary + "\n")
                live_state.sessions[target_sid] = ExtractedSessionMemory(
                    session_id=target_sid,
                    source_updated_at=target_updated_at,
                    generated_at=target_now,
                    schema_version=_MEMORY_SCHEMA_VERSION,
                    work_dir=canonical_work_dir,
                    raw_memory=target_raw,
                    rollout_summary=target_summary,
                    rollout_slug=target_slug,
                    usage_count=prev.usage_count if prev is not None else 0,
                    last_usage=prev.last_usage if prev is not None else 0.0,
                )
                _save_state(memory_dir, live_state)
                return bool(target_raw)

        if await asyncio.to_thread(_commit_phase1):
            extracted_count += 1

    return extracted_count


async def run_phase2_consolidation(
    *,
    work_dir: Path,
    llm_client: LLMClientABC,
) -> bool:
    """Consolidate ranked Phase 1 memories into `memory_summary.md` and `MEMORY.md` when inputs changed."""
    memory_dir = resolve_memory_store_dir(work_dir)
    canonical_work_dir = str(work_dir.resolve())
    memory_dir.mkdir(parents=True, exist_ok=True)
    summary_path = memory_dir / MEMORY_SUMMARY_FILE
    index_path = memory_dir / "MEMORY.md"

    def _snapshot() -> tuple[list[ExtractedSessionMemory], str, str, str, str] | None:
        with FileLock(str(_lock_file(memory_dir)), timeout=5):
            state = _load_state(memory_dir)
            active = _select_active_memories(state, canonical_work_dir=canonical_work_dir)
            if not active:
                # If all memories expired after a prior publication, clear the stale system summary.
                if state.last_phase2_fingerprint and summary_path.is_file():
                    existing_text, _ = _read_text_and_sha(summary_path)
                    if existing_text.lstrip().startswith("v1"):
                        with contextlib.suppress(OSError):
                            summary_path.unlink()
                    state.last_phase2_fingerprint = ""
                    state.last_phase2_at = time.time()
                    _save_state(memory_dir, state)
                return None

            fingerprint = _phase2_fingerprint(active)
            existing_summary, _ = _read_text_and_sha(summary_path)
            existing_index, index_sha = _read_text_and_sha(index_path)
            if (
                state.last_phase2_fingerprint == fingerprint
                and (state.last_phase2_index_sha is None or state.last_phase2_index_sha == index_sha)
                and summary_path.is_file()
                and index_path.is_file()
            ):
                return None
            return active, fingerprint, existing_summary, existing_index, index_sha

    try:
        snap = await asyncio.to_thread(_snapshot)
    except _CorruptMemoryStateError as exc:
        log_debug(f"[Memory Phase 2] {exc}", debug_type=DebugType.EXECUTION)
        return False
    if snap is None:
        return False

    active, fingerprint, existing_summary, existing_index, baseline_index_sha = snap
    # Redact existing files BEFORE sending to the consolidation model.
    safe_existing_summary = redact_secrets(existing_summary)
    safe_existing_index = redact_secrets(existing_index)
    raw_entries = "\n\n".join(
        f"### [{m.session_id}] (uses={m.usage_count})\n{redact_secrets(m.raw_memory)}" for m in active
    )
    prompt = (
        f"<existing_memory_summary>\n{safe_existing_summary}\n</existing_memory_summary>\n\n"
        f"<existing_memory_index>\n{safe_existing_index}\n</existing_memory_index>\n\n"
        f"<extracted_memories>\n{raw_entries}\n</extracted_memories>"
    )
    call_param = llm_param.LLMCallParameter(
        input=[message.UserMessage(parts=[message.TextPart(text=prompt)])],
        system=PHASE2_CONSOLIDATION_SYSTEM_PROMPT,
        session_id=f"memory-p2-{ProjectPaths.for_work_dir(work_dir).project_key[:24]}",
        max_tokens=3500,
        effort="low",
    )
    output = await request_auxiliary_text(
        call_param,
        llm_client,
        LLMRequestLog(),
        kind="memory",
        label="phase2_consolidate",
    )
    parsed = _parse_json_object(output.text)
    if parsed is None:
        return False

    raw_summary = parsed.get("memory_summary")
    raw_index = parsed.get("memory_index")
    if not isinstance(raw_summary, str) or not isinstance(raw_index, str):
        return False

    new_summary = redact_secrets(raw_summary.strip())
    new_index = redact_secrets(raw_index.strip())
    if not new_summary or not new_index:
        return False
    if not new_summary.startswith("v1"):
        new_summary = f"v1\n\n{new_summary}"
    new_summary = trim_memory_summary_to_token_budget(new_summary)
    if not new_summary:
        return False

    def _publish() -> bool:
        with FileLock(str(_lock_file(memory_dir)), timeout=5):
            live_state = _load_state(memory_dir)
            if not live_state.work_dir:
                live_state.work_dir = canonical_work_dir
            live_active = _select_active_memories(live_state, canonical_work_dir=canonical_work_dir)
            live_fingerprint = _phase2_fingerprint(live_active) if live_active else ""
            _, live_index_sha = _read_text_and_sha(index_path)
            # Discard stale results if inputs or user-edited MEMORY.md changed while LLM was running.
            if live_fingerprint != fingerprint or live_index_sha != baseline_index_sha:
                return False
            summary_payload = new_summary.rstrip() + "\n"
            index_payload = new_index.rstrip() + "\n"
            _atomic_write_text(summary_path, summary_payload)
            _atomic_write_text(index_path, index_payload)
            live_state.last_phase2_fingerprint = fingerprint
            live_state.last_phase2_index_sha = _sha256_text(index_payload)
            live_state.last_phase2_at = time.time()
            _save_state(memory_dir, live_state)
            return True

    return await asyncio.to_thread(_publish)


async def run_background_memory_consolidation(
    *,
    work_dir: Path,
    llm_client: LLMClientABC,
    exclude_session_id: str | None = None,
) -> bool:
    """Run Phase 1 extraction followed by Phase 2 consolidation in the background."""
    if os.environ.get("KLAUDE_BACKGROUND_MEMORY", "1") == "0":
        return False
    try:
        await run_phase1_extraction(
            work_dir=work_dir,
            llm_client=llm_client,
            exclude_session_id=exclude_session_id,
        )
        return await run_phase2_consolidation(work_dir=work_dir, llm_client=llm_client)
    except Exception as exc:
        log_debug(f"[Memory Consolidation] background run skipped: {exc}", debug_type=DebugType.EXECUTION)
        return False
