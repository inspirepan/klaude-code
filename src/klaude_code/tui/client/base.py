"""Runtime snapshot shared by the TUI runner and in-process execution adapter."""

from __future__ import annotations

from dataclasses import dataclass, field

from klaude_code.protocol.models.session_status import SessionStatus, SessionStatusCategory


@dataclass
class SessionInfoSnapshot:
    """Snapshot of the locally owned session."""

    session_id: str = ""
    state: SessionStatusCategory = "idle"
    status: SessionStatus = field(default_factory=SessionStatus)
    model_config_name: str | None = None
    #: The model the next request will use, read from the live client. The
    #: prompt bar falls back to ``model_config_name`` when it is absent.
    active_model_name: str | None = None
    provider_name: str | None = None
    model_label: str | None = None
    provider_label: str | None = None
    effort: str | None = None
    supported_efforts: tuple[str, ...] = field(default_factory=tuple)
    speed: str | None = None
    work_dir: str | None = None
    title: str | None = None
    steering: tuple[str, ...] = field(default_factory=tuple)
    follow_ups: tuple[str, ...] = field(default_factory=tuple)
    is_replay_snapshot: bool = False
    replay_through_event_seq: int = 0
    has_user_messages: bool = False
