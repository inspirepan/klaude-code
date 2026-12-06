"""CLI routing to online process sockets or persisted session history."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from klaude_code.app.peer_endpoint import EndpointRecord, call_endpoint, registered_endpoints
from klaude_code.app.process_queries import offline_status, session_snapshot
from klaude_code.app.session_index import SessionIndex, SessionSummary
from klaude_code.app.session_index import resolve_session_target as _resolve
from klaude_code.protocol.peer import PeerMessage
from klaude_code.session import Session


def _summaries() -> list[SessionSummary]:
    index = SessionIndex(home=Path.home())
    return index.list_all()


async def _online() -> dict[str, EndpointRecord]:
    records = registered_endpoints()
    replies = await asyncio.gather(*(call_endpoint(record, "info") for record in records), return_exceptions=True)
    return {
        peer.session_id: record
        for reply in replies
        if isinstance(reply, dict)
        for record in [EndpointRecord.model_validate(reply)]
        for peer in record.sessions
    }


async def _resolve_session(target: str) -> tuple[SessionSummary, EndpointRecord | None]:
    online, summaries = await asyncio.gather(_online(), asyncio.to_thread(_summaries))
    summary = _resolve(summaries, target)
    return summary, online.get(summary.id)


async def _require_online_session(target: str) -> tuple[SessionSummary, EndpointRecord]:
    summary, record = await _resolve_session(target)
    if record is None:
        raise ValueError(f"Session {summary.id} is offline; resume it explicitly with klaude -r")
    return summary, record


async def _list_sessions(
    *,
    targets: Sequence[str] = (),
    group: str | None = None,
    dir_: str | None = None,
    states: Sequence[str] | None = None,
    limit: int = 0,
    include_archived: bool = False,
    include_children: bool = False,
    include_history: bool = False,
    include_model_source: bool = False,
) -> list[dict[str, Any]]:
    online = await _online()
    if not online and not include_history and not targets:
        return []
    summaries = await asyncio.to_thread(_summaries)
    selected = [_resolve(summaries, target) for target in targets]
    candidates = selected if selected else summaries
    resolved_dir = Path(dir_).resolve() if dir_ else None
    rows: list[dict[str, Any]] = []
    for summary in candidates:
        record = online.get(summary.id)
        if record is None and not include_history:
            continue
        if not include_archived and summary.archived:
            continue
        if not include_children and summary.parent_session_id is not None and not selected:
            continue
        if group and summary.group != group:
            continue
        if resolved_dir is not None and Path(summary.work_dir).resolve() != resolved_dir:
            continue
        row = asdict(summary)
        session = Session.load_meta(summary.id, work_dir=Path(summary.work_dir))
        status = offline_status(session)
        row.update(
            runtime=summary.runtime.model_dump(mode="json") if summary.runtime is not None else None,
            state=status.category,
            status=status.model_dump(mode="json"),
            pending=False,
            model=summary.model_config_name or summary.model_name,
            online=record is not None,
        )
        if record is not None:
            try:
                row.update(await call_endpoint(record, "snapshot", session_id=summary.id, summary=True))
            except (OSError, ValueError, TimeoutError):
                if not include_history:
                    continue
                row["online"] = False
        if include_model_source and not row["online"]:
            row["_model_source"] = "selector" if summary.model_config_name else "api_id"
        if states and row["state"] not in states:
            continue
        rows.append(row)
    rows.sort(key=lambda row: ({"needs_you": 0, "working": 1, "idle": 2}[row["state"]], -row["updated_at"]))
    return rows[:limit] if limit > 0 else rows


def list_sessions(
    *,
    targets: Sequence[str] = (),
    group: str | None = None,
    dir_: str | None = None,
    states: Sequence[str] | None = None,
    limit: int = 0,
    include_archived: bool = False,
    include_children: bool = False,
    include_history: bool = False,
    include_model_source: bool = False,
) -> list[dict[str, Any]]:
    return asyncio.run(
        _list_sessions(
            targets=targets,
            group=group,
            dir_=dir_,
            states=states,
            limit=limit,
            include_archived=include_archived,
            include_children=include_children,
            include_history=include_history,
            include_model_source=include_model_source,
        )
    )


async def _get_session_snapshot(
    target: str,
    *,
    turns: int | None = None,
    transcript: bool = False,
    include_model_source: bool = False,
) -> dict[str, Any]:
    summary, record = await _resolve_session(target)
    if record is not None:
        params: dict[str, Any] = {}
        if turns is not None:
            params["turns"] = turns
        if transcript:
            params["transcript"] = True
        with contextlib.suppress(OSError, ValueError, TimeoutError):
            return await call_endpoint(record, "snapshot", session_id=summary.id, **params)
    session = await asyncio.to_thread(Session.load, summary.id, work_dir=Path(summary.work_dir))
    snapshot = session_snapshot(session, turns=turns, transcript=transcript)
    if include_model_source:
        snapshot["_model_source"] = "selector" if session.model_config_name else "api_id"
    return snapshot


def get_session_snapshot(
    target: str,
    *,
    turns: int | None = None,
    transcript: bool = False,
    include_model_source: bool = False,
) -> dict[str, Any]:
    return asyncio.run(
        _get_session_snapshot(
            target,
            turns=turns,
            transcript=transcript,
            include_model_source=include_model_source,
        )
    )


async def _send_message(
    target: str,
    *,
    text: str,
    sender: str | None = None,
    message_id: str | None = None,
    reply_to: str | None = None,
    expected_operation_id: str | None = None,
) -> dict[str, Any]:
    summary, record = await _require_online_session(target)
    peer = PeerMessage(
        id=message_id or uuid4().hex,
        recipient=summary.id,
        body=text,
        sender_label=sender or "external",
        reply_to=reply_to,
    )
    receipt = await call_endpoint(
        record,
        "deliver",
        message=peer.model_dump(mode="json"),
        expected_operation_id=expected_operation_id,
    )
    return {"session_id": summary.id, **receipt}


def send_message(
    target: str,
    *,
    text: str,
    sender: str | None = None,
    message_id: str | None = None,
    reply_to: str | None = None,
    expected_operation_id: str | None = None,
) -> dict[str, Any]:
    return asyncio.run(
        _send_message(
            target,
            text=text,
            sender=sender,
            message_id=message_id,
            reply_to=reply_to,
            expected_operation_id=expected_operation_id,
        )
    )


async def _respond_interaction(
    target: str,
    *,
    action: Literal["deny", "option", "text"],
    option: int | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    summary, record = await _require_online_session(target)
    payload: dict[str, Any] = {"action": action}
    if option is not None:
        payload["option"] = option
    if text is not None:
        payload["text"] = text
    return await call_endpoint(record, "respond", session_id=summary.id, response=payload)


def respond_interaction(
    target: str,
    *,
    action: Literal["deny", "option", "text"],
    option: int | None = None,
    text: str | None = None,
) -> dict[str, Any]:
    return asyncio.run(_respond_interaction(target, action=action, option=option, text=text))


async def _control_session(target: str, *, action: Literal["resume", "dismiss"]) -> dict[str, Any]:
    summary, record = await _require_online_session(target)
    return await call_endpoint(record, "control", session_id=summary.id, action=action)


def control_session(target: str, *, action: Literal["resume", "dismiss"]) -> dict[str, Any]:
    return asyncio.run(_control_session(target, action=action))


async def _interrupt_session(target: str) -> dict[str, Any]:
    summary, record = await _require_online_session(target)
    return await call_endpoint(record, "interrupt", session_id=summary.id)


def interrupt_session(target: str) -> dict[str, Any]:
    return asyncio.run(_interrupt_session(target))


async def _stop_children(target: str) -> dict[str, Any]:
    summary, record = await _require_online_session(target)
    return await call_endpoint(record, "stop-children", session_id=summary.id)


def stop_children(target: str) -> dict[str, Any]:
    return asyncio.run(_stop_children(target))


async def _manage_tasks(target: str, request: dict[str, Any]) -> dict[str, Any]:
    summary, record = await _require_online_session(target)
    return await call_endpoint(record, "tasks", session_id=summary.id, request=request)


def manage_tasks(target: str, request: dict[str, Any]) -> dict[str, Any]:
    return asyncio.run(_manage_tasks(target, request))


def spawn_process(payload: dict[str, Any]) -> dict[str, Any]:
    directory = Path(payload["work_dir"]).expanduser().resolve()
    if not directory.is_dir():
        raise ValueError(f"work_dir does not exist: {directory}")
    from klaude_code.config import load_config
    from klaude_code.protocol.sub_agent import get_all_names
    from klaude_code.skill.builtin_sync import sync_builtin_skills

    agent = payload.get("agent") or "main"
    if agent not in {"main", *get_all_names()}:
        raise ValueError(f"Unknown agent type: {agent}")
    config = load_config()
    model = payload.get("model")
    if model is not None and not config.iter_model_config_candidates(model):
        raise ValueError(f"Model is unavailable: {model}")
    name = payload.get("name")
    if name and any(item.name == name and not item.archived for item in _summaries()):
        raise ValueError(f"Name is already used: {name}")
    sync_builtin_skills()
    session_id = uuid4().hex
    root = Path.home() / ".klaude" / "run" / "spawn"
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    input_path = root / f"{session_id}.json"
    ready_path = root / f"{session_id}.ready"
    fd = os.open(input_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as file:
        json.dump({**payload, "session_id": session_id}, file)
    log_path = root / f"{session_id}.log"
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(log_fd, "wb") as output:
        child = subprocess.Popen(
            [sys.executable, "-m", "klaude_code.cli.process_worker", str(input_path)],
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
            cwd=directory,
            env={key: value for key, value in os.environ.items() if key != "OSC7577_TOKEN"},
        )
    deadline = time.monotonic() + 30
    try:
        while time.monotonic() < deadline:
            if ready_path.is_file():
                result = json.loads(ready_path.read_text())
                if result.get("error"):
                    raise ValueError(result["error"])
                return result
            if child.poll() is not None:
                raise ValueError(f"Agent process exited during startup; see {log_path}")
            time.sleep(0.05)
        # Startup may still succeed; preserve the ID so the caller can inspect it.
        raise ValueError(f"Agent startup timed out for {session_id}; see {log_path}")
    finally:
        if child.poll() is not None or ready_path.is_file():
            input_path.unlink(missing_ok=True)
            ready_path.unlink(missing_ok=True)
