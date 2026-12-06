"""Two-phase background cross-session memory consolidation with citation feedback.

Inspired by Codex's memories pipeline:
- Phase 1: Extract structured raw_memory + rollout_summary from completed sessions
  (with a strict No-Op minimum-signal gate and secret redaction).
- Phase 2: Consolidate ranked active memories into progressive-disclosure files
  (`memory_summary.md` <= 2500 tokens + full `MEMORY.md`), skipping when the
  deterministic input fingerprint is unchanged.
- Read/Citation loop: Parse `<oai-mem-citation>` blocks in assistant responses
  to increment `usage_count` and refresh `last_usage` for retention ranking.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from filelock import FileLock
from pydantic import BaseModel, Field

from klaude_code.agent.llm_request import LLMRequestLog, request_auxiliary_text
from klaude_code.const import ProjectPaths
from klaude_code.llm import LLMClientABC
from klaude_code.log import DebugType, log_debug
from klaude_code.prompts.memory_consolidation import (
    PHASE1_EXTRACTION_SYSTEM_PROMPT,
    PHASE2_CONSOLIDATION_SYSTEM_PROMPT,
)
from klaude_code.protocol import llm_param, message

MEMORY_SUMMARY_FILE = "memory_summary.md"
MEMORY_SUMMARY_MAX_CHARS = 10_000  # ~2,500 tokens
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


class ExtractedSessionMemory(BaseModel):
    session_id: str
    source_updated_at: float
    generated_at: float
    raw_memory: str = ""
    rollout_summary: str = ""
    rollout_slug: str = ""
    usage_count: int = 0
    last_usage: float = 0.0


class MemoryConsolidationState(BaseModel):
    version: int = 1
    sessions: dict[str, ExtractedSessionMemory] = Field(default_factory=dict)
    last_phase2_fingerprint: str | None = None
    last_phase2_at: float | None = None


def redact_secrets(text: str) -> str:
    """Strip common API keys, tokens, JWTs, and private keys before persisting memory."""
    redacted = text
    for pattern, replacement in _SECRET_PATTERNS:
        redacted = pattern.sub(replacement, redacted)
    return redacted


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


def _load_state(memory_dir: Path) -> MemoryConsolidationState:
    path = _state_file(memory_dir)
    if not path.is_file():
        return MemoryConsolidationState()
    try:
        return MemoryConsolidationState.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return MemoryConsolidationState()


def _save_state(memory_dir: Path, state: MemoryConsolidationState) -> None:
    memory_dir.mkdir(parents=True, exist_ok=True)
    path = _state_file(memory_dir)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(state.model_dump_json(indent=2), encoding="utf-8")
    tmp.replace(path)


def record_memory_citations(work_dir: Path, assistant_text: str) -> int:
    """Increment usage_count and last_usage for any cited memories in ``assistant_text``."""
    cited_ids = parse_memory_citations(assistant_text)
    if not cited_ids:
        return 0
    memory_dir = ProjectPaths.for_work_dir(work_dir).memory_dir
    if not _state_file(memory_dir).is_file():
        return 0
    memory_dir.mkdir(parents=True, exist_ok=True)
    now = time.time()
    updated = 0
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
    """Read a persisted session's events.jsonl into a compact bounded transcript for Phase 1."""
    if not events_file.is_file():
        return ""
    lines_out: list[str] = []
    total_chars = 0
    try:
        raw_lines = events_file.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""

    for raw in raw_lines:
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        role = obj.get("role")
        if role not in {"user", "assistant"}:
            continue
        if role == "user" and obj.get("source") in {"shell_completion", "task_completion", "peer_message"}:
            continue
        parts = obj.get("parts")
        if not isinstance(parts, list):
            continue
        text_chunks = [
            str(p.get("text", "")) for p in parts if isinstance(p, dict) and p.get("type") == "text" and p.get("text")
        ]
        if not text_chunks:
            continue
        chunk = f"[{role}]: " + "\n".join(text_chunks).strip()
        if len(chunk) > 2000:
            chunk = chunk[:2000] + "…"
        if total_chars + len(chunk) > _PHASE1_MAX_TRANSCRIPT_CHARS:
            break
        lines_out.append(chunk)
        total_chars += len(chunk)
    return "\n\n".join(lines_out)


def _select_active_memories(
    state: MemoryConsolidationState,
    *,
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
        if rec.raw_memory.strip() and max(rec.last_usage, rec.generated_at) >= cutoff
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


def has_pending_memory_work(work_dir: Path, *, exclude_session_id: str | None = None) -> bool:
    """Fast local check for whether Phase 1 or Phase 2 background memory work is pending."""
    if os.environ.get("KLAUDE_BACKGROUND_MEMORY", "1") == "0":
        return False
    paths = ProjectPaths.for_work_dir(work_dir)
    if not paths.sessions_dir.is_dir():
        return False
    state = _load_state(paths.memory_dir)
    for session_dir in paths.sessions_dir.iterdir():
        if not session_dir.is_dir():
            continue
        sid = session_dir.name
        if sid == exclude_session_id:
            continue
        events_file = session_dir / "events.jsonl"
        if not events_file.is_file():
            continue
        meta_file = session_dir / "meta.json"
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
            if isinstance(meta, dict) and (meta.get("parent_session_id") or meta.get("sub_agent_state")):
                continue
            updated_at = (
                float(meta.get("updated_at", events_file.stat().st_mtime))
                if isinstance(meta, dict)
                else events_file.stat().st_mtime
            )
        except (OSError, ValueError):
            continue
        existing = state.sessions.get(sid)
        if existing is None or existing.source_updated_at < updated_at:
            return True

    active = _select_active_memories(state)
    if not active:
        return False
    summary_path = paths.memory_dir / MEMORY_SUMMARY_FILE
    return state.last_phase2_fingerprint != _phase2_fingerprint(active) or not summary_path.is_file()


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
    memory_dir = paths.memory_dir
    memory_dir.mkdir(parents=True, exist_ok=True)

    with FileLock(str(_lock_file(memory_dir)), timeout=5):
        state = _load_state(memory_dir)

    candidates: list[tuple[float, str, Path]] = []
    for session_dir in paths.sessions_dir.iterdir():
        if not session_dir.is_dir():
            continue
        sid = session_dir.name
        if sid == exclude_session_id:
            continue
        meta_file = session_dir / "meta.json"
        events_file = session_dir / "events.jsonl"
        if not events_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.is_file() else {}
            if isinstance(meta, dict) and (meta.get("parent_session_id") or meta.get("sub_agent_state")):
                continue
            updated_at = (
                float(meta.get("updated_at", events_file.stat().st_mtime))
                if isinstance(meta, dict)
                else events_file.stat().st_mtime
            )
        except (OSError, ValueError):
            continue

        existing = state.sessions.get(sid)
        if existing is not None and existing.source_updated_at >= updated_at:
            continue
        candidates.append((updated_at, sid, events_file))

    candidates.sort(key=lambda item: -item[0])
    extracted_count = 0
    request_log = LLMRequestLog()

    for updated_at, sid, events_file in candidates[:max_sessions]:
        transcript = _serialize_session_events_for_phase1(events_file)
        if len(transcript) < 200:
            # Too short to contain meaningful cross-session memory; mark processed as no-op.
            with FileLock(str(_lock_file(memory_dir)), timeout=5):
                live_state = _load_state(memory_dir)
                live_state.sessions[sid] = ExtractedSessionMemory(
                    session_id=sid,
                    source_updated_at=updated_at,
                    generated_at=time.time(),
                )
                _save_state(memory_dir, live_state)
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
            raw_mem = redact_secrets(str(parsed.get("raw_memory", "")).strip())
            summary = redact_secrets(str(parsed.get("rollout_summary", "")).strip())
            slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(parsed.get("rollout_slug", "")).strip()).strip("-")[:48]
        except Exception as exc:
            log_debug(f"[Memory Phase 1] failed for {sid}: {exc}", debug_type=DebugType.EXECUTION)
            continue

        now = time.time()
        with FileLock(str(_lock_file(memory_dir)), timeout=5):
            live_state = _load_state(memory_dir)
            prev = live_state.sessions.get(sid)
            live_state.sessions[sid] = ExtractedSessionMemory(
                session_id=sid,
                source_updated_at=updated_at,
                generated_at=now,
                raw_memory=raw_mem,
                rollout_summary=summary,
                rollout_slug=slug,
                usage_count=prev.usage_count if prev is not None else 0,
                last_usage=prev.last_usage if prev is not None else 0.0,
            )
            _save_state(memory_dir, live_state)

        if summary:
            summaries_dir = memory_dir / "rollout_summaries"
            summaries_dir.mkdir(parents=True, exist_ok=True)
            (summaries_dir / f"{sid}.md").write_text(summary + "\n", encoding="utf-8")
        if raw_mem:
            extracted_count += 1

    return extracted_count


async def run_phase2_consolidation(
    *,
    work_dir: Path,
    llm_client: LLMClientABC,
) -> bool:
    """Consolidate ranked Phase 1 memories into `memory_summary.md` and `MEMORY.md` when inputs changed."""
    memory_dir = ProjectPaths.for_work_dir(work_dir).memory_dir
    memory_dir.mkdir(parents=True, exist_ok=True)
    summary_path = memory_dir / MEMORY_SUMMARY_FILE
    index_path = memory_dir / "MEMORY.md"

    with FileLock(str(_lock_file(memory_dir)), timeout=5):
        state = _load_state(memory_dir)
        active = _select_active_memories(state)
        if not active:
            return False
        fingerprint = _phase2_fingerprint(active)
        if state.last_phase2_fingerprint == fingerprint and summary_path.is_file():
            return False

    existing_summary = summary_path.read_text(encoding="utf-8", errors="replace") if summary_path.is_file() else ""
    existing_index = index_path.read_text(encoding="utf-8", errors="replace") if index_path.is_file() else ""
    raw_entries = "\n\n".join(f"### [{m.session_id}] (uses={m.usage_count})\n{m.raw_memory}" for m in active)
    prompt = (
        f"<existing_memory_summary>\n{existing_summary}\n</existing_memory_summary>\n\n"
        f"<existing_memory_index>\n{existing_index}\n</existing_memory_index>\n\n"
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

    new_summary = redact_secrets(str(parsed.get("memory_summary", "")).strip())
    new_index = redact_secrets(str(parsed.get("memory_index", "")).strip())
    if not new_summary:
        return False
    if not new_summary.startswith("v1"):
        new_summary = f"v1\n\n{new_summary}"
    if len(new_summary) > MEMORY_SUMMARY_MAX_CHARS:
        new_summary = new_summary[:MEMORY_SUMMARY_MAX_CHARS].rstrip() + "\n"

    with FileLock(str(_lock_file(memory_dir)), timeout=5):
        summary_path.write_text(new_summary.rstrip() + "\n", encoding="utf-8")
        if new_index:
            index_path.write_text(new_index.rstrip() + "\n", encoding="utf-8")
        live_state = _load_state(memory_dir)
        live_state.last_phase2_fingerprint = fingerprint
        live_state.last_phase2_at = time.time()
        _save_state(memory_dir, live_state)
    return True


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
