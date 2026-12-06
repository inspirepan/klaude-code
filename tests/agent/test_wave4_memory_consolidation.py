from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import override

from klaude_code.agent.attachments.memory import load_auto_memories
from klaude_code.agent.memory_consolidation import (
    MEMORY_SUMMARY_FILE,
    parse_memory_citations,
    record_memory_citations,
    redact_secrets,
    run_background_memory_consolidation,
    run_phase1_extraction,
    run_phase2_consolidation,
)
from klaude_code.const import ProjectPaths
from klaude_code.llm.client import LLMClientABC, LLMStreamABC
from klaude_code.protocol import llm_param, message


class _ScriptedStream(LLMStreamABC):
    def __init__(self, text: str) -> None:
        self._text = text

    @override
    def __aiter__(self) -> AsyncGenerator[message.LLMStreamItem]:
        async def _gen() -> AsyncGenerator[message.LLMStreamItem]:
            yield message.AssistantMessage(
                parts=[message.TextPart(text=self._text)],
                stop_reason="stop",
            )

        return _gen()

    @override
    def get_partial_message(self) -> message.AssistantMessage | None:
        return None


class _ScriptedLLMClient(LLMClientABC):
    def __init__(self, responses: list[str]) -> None:
        super().__init__(
            llm_param.LLMConfigParameter(
                protocol=llm_param.LLMClientProtocol.RESPONSES,
                model_id="gpt-5.4",
            )
        )
        self._responses = list(responses)
        self.calls: list[llm_param.LLMCallParameter] = []

    @override
    async def call(self, param: llm_param.LLMCallParameter) -> LLMStreamABC:
        self.calls.append(param)
        return _ScriptedStream(self._responses.pop(0))


def test_secret_redaction_and_citation_parsing() -> None:
    raw = "Use key sk-proj-abcdefghijklmnopqrstuvwxyz12345 and Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NSJ9.abcdefghij123456"
    redacted = redact_secrets(raw)
    assert "sk-proj-" not in redacted
    assert "eyJhbGci" not in redacted
    assert "[REDACTED_API_KEY]" in redacted

    reply = "Done.\n<oai-mem-citation><rollout_ids>sess_alpha123, sess_beta456</rollout_ids></oai-mem-citation>"
    assert parse_memory_citations(reply) == ["sess_alpha123", "sess_beta456"]


def test_two_phase_memory_consolidation_end_to_end_and_idempotency(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    work = tmp_path / "repo"
    work.mkdir()

    # Seed one completed historical root session on disk using the REAL production JSONL encoder
    from klaude_code.session.codec import encode_jsonl_line

    paths = ProjectPaths.for_work_dir(work)
    hist_sid = "sess_history01"
    hist_dir = paths.session_dir(hist_sid)
    hist_dir.mkdir(parents=True)
    (hist_dir / "meta.json").write_text(
        json.dumps({"updated_at": 1700000000.0, "work_dir": str(work.resolve())}),
        encoding="utf-8",
    )
    raw_secret = "sk-proj-secretinputtoken1234567890abcd"
    events_lines = [
        encode_jsonl_line(
            message.UserMessage(
                parts=[
                    message.TextPart(
                        text=f"Always use uv instead of pip and run make lint before commits. Secret={raw_secret} "
                        + ("detail " * 40)
                    )
                ]
            )
        ),
        encode_jsonl_line(
            message.AssistantMessage(
                parts=[message.TextPart(text="Understood, using uv and make lint for all changes in this repo.")]
            )
        ),
    ]
    (hist_dir / "events.jsonl").write_text("\n".join(events_lines) + "\n", encoding="utf-8")

    phase1_json = json.dumps(
        {
            "raw_memory": "User requires uv (never pip) and make lint before commits. Token sk-proj-abcdefghijklmnopqrstuvwxyz99999",
            "rollout_summary": "Established uv and make lint workflow conventions.",
            "rollout_slug": "uv-and-lint-workflow",
        }
    )
    phase2_json = json.dumps(
        {
            "memory_summary": "v1\n\n- Use uv, never pip [sess_history01]\n- Run make lint before commits",
            "memory_index": "# Project Memory\n\n- Use uv, never pip\n- Run make lint before commits",
        }
    )

    client = _ScriptedLLMClient([phase1_json, phase2_json])
    updated = asyncio.run(
        run_background_memory_consolidation(
            work_dir=work,
            llm_client=client,
            exclude_session_id="active_session",
        )
    )
    assert updated is True
    assert len(client.calls) == 2
    # Secret must be redacted BEFORE sending transcript to Phase 1 LLM.
    p1_sent_text = message.join_text_parts(client.calls[0].input[0].parts)  # type: ignore[union-attr]
    assert raw_secret not in p1_sent_text
    assert "[REDACTED_API_KEY]" in p1_sent_text

    summary_file = paths.memory_dir / MEMORY_SUMMARY_FILE
    index_file = paths.memory_dir / "MEMORY.md"
    assert summary_file.is_file()
    assert index_file.is_file()
    assert "sk-proj-" not in summary_file.read_text(encoding="utf-8")
    assert (paths.memory_dir / "rollout_summaries" / f"{hist_sid}.md").is_file()

    # Running again with unchanged sessions skips both Phase 1 and Phase 2 (0 LLM calls!)
    p1_again = asyncio.run(run_phase1_extraction(work_dir=work, llm_client=client, exclude_session_id="active_session"))
    p2_again = asyncio.run(run_phase2_consolidation(work_dir=work, llm_client=client))
    assert p1_again == 0
    assert p2_again is False
    assert len(client.calls) == 2

    # Read path prefers consolidated memory_summary.md over duplicating MEMORY.md
    loaded = load_auto_memories(work)
    assert len(loaded) == 1
    assert loaded[0].path == str(summary_file)
    assert "Use uv, never pip" in loaded[0].content

    # Citation feedback increments usage_count
    count = record_memory_citations(
        work, "Applied rules.\n<oai-mem-citation><rollout_ids>sess_history01</rollout_ids></oai-mem-citation>"
    )
    assert count == 1
    state_data = json.loads((paths.memory_dir / "consolidation_state.json").read_text(encoding="utf-8"))
    assert state_data["sessions"][hist_sid]["usage_count"] == 1
    assert state_data["sessions"][hist_sid]["last_usage"] > 0


def test_corrupt_memory_state_is_never_overwritten(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    work = tmp_path / "repo_corrupt"
    work.mkdir()
    paths = ProjectPaths.for_work_dir(work)
    paths.memory_dir.mkdir(parents=True)
    state_file = paths.memory_dir / "consolidation_state.json"
    state_file.write_text("{corrupt json", encoding="utf-8")
    paths.sessions_dir.mkdir(parents=True)

    client = _ScriptedLLMClient([])
    updated = asyncio.run(run_background_memory_consolidation(work_dir=work, llm_client=client))
    assert updated is False
    assert state_file.read_text(encoding="utf-8") == "{corrupt json"


def test_legacy_v1_empty_memory_record_reextracts_without_mtime_change(tmp_path: Path, monkeypatch) -> None:
    from klaude_code.agent.memory_consolidation import has_pending_memory_work, resolve_memory_store_dir
    from klaude_code.session.codec import encode_jsonl_line

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    work = tmp_path / "repo_legacy_v1"
    work.mkdir()
    paths = ProjectPaths.for_work_dir(work)
    hist_sid = "legacy_sess_01"
    hist_dir = paths.sessions_dir / hist_sid
    hist_dir.mkdir(parents=True)
    updated_at = 1_700_000_123.0
    (hist_dir / "meta.json").write_text(
        json.dumps({"id": hist_sid, "work_dir": str(work), "updated_at": updated_at}),
        encoding="utf-8",
    )
    (hist_dir / "events.jsonl").write_text(
        encode_jsonl_line(
            message.UserMessage(
                parts=[
                    message.TextPart(
                        text="Remember this repository rule: always run make pre-push to verify formatting, linting, import-linter, pytest, and dist builds before pushing any commit."
                    )
                ]
            )
        )
        + "\n"
        + encode_jsonl_line(
            message.AssistantMessage(
                parts=[
                    message.TextPart(
                        text="Noted. I will always run make pre-push and confirm ruff, ty, import-linter, pytest, and build succeed before pushing."
                    )
                ],
                stop_reason="stop",
            )
        )
        + "\n",
        encoding="utf-8",
    )

    # Legacy v1 state JSON: top-level version=1, session entry has NO schema_version field and empty raw_memory.
    mem_dir = resolve_memory_store_dir(work)
    mem_dir.mkdir(parents=True, exist_ok=True)
    (mem_dir / "consolidation_state.json").write_text(
        json.dumps(
            {
                "version": 1,
                "sessions": {
                    hist_sid: {
                        "session_id": hist_sid,
                        "source_updated_at": updated_at,
                        "generated_at": updated_at,
                        "raw_memory": "",
                        "rollout_summary": "",
                        "rollout_slug": "",
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    assert has_pending_memory_work(work) is True

    phase1_json = json.dumps(
        {
            "raw_memory": "Run make pre-push before pushing.",
            "rollout_summary": "# Pre-push\n- Always run make pre-push.",
            "rollout_slug": "pre-push",
        }
    )
    client = _ScriptedLLMClient([phase1_json])
    extracted = asyncio.run(run_phase1_extraction(work_dir=work, llm_client=client))
    assert extracted == 1
    assert len(client.calls) == 1
    state_data = json.loads((mem_dir / "consolidation_state.json").read_text(encoding="utf-8"))
    assert state_data["sessions"][hist_sid]["schema_version"] == 2
    assert "make pre-push" in state_data["sessions"][hist_sid]["raw_memory"]


def test_colliding_work_dir_keys_isolate_memory_stores(tmp_path: Path, monkeypatch) -> None:
    from klaude_code.agent.memory_consolidation import resolve_memory_store_dir

    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    (tmp_path / "home").mkdir()
    work_a = tmp_path / "a-b"
    work_b = tmp_path / "a" / "b"
    work_a.mkdir(parents=True)
    work_b.mkdir(parents=True)
    # Confirm ProjectPaths collides on these two paths.
    assert ProjectPaths.for_work_dir(work_a).memory_dir == ProjectPaths.for_work_dir(work_b).memory_dir

    dir_a = resolve_memory_store_dir(work_a)
    dir_a.mkdir(parents=True, exist_ok=True)
    (dir_a / "consolidation_state.json").write_text(
        json.dumps({"version": 2, "work_dir": str(work_a.resolve()), "sessions": {}}),
        encoding="utf-8",
    )
    (dir_a / MEMORY_SUMMARY_FILE).write_text("v1\nProject A private fact", encoding="utf-8")

    # work_b must resolve to an isolated subdirectory and must not read work_a's memory.
    dir_b = resolve_memory_store_dir(work_b)
    assert dir_b != dir_a
    assert load_auto_memories(work_b) == []
    loaded_a = load_auto_memories(work_a)
    assert len(loaded_a) == 1
    assert "Project A private fact" in loaded_a[0].content
