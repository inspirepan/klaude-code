"""Chronological date delta attachment for cache-stable session baselines."""

from __future__ import annotations

import datetime
import re

from klaude_code.protocol import message
from klaude_code.session import Session

_DATE_DELTA_RE = re.compile(r"Current date is now (\d{4}-\d{2}-\d{2})\.")


def session_baseline_date(created_at: float | datetime.datetime) -> str:
    """Format a session's creation timestamp into its frozen YYYY-MM-DD baseline date."""
    if isinstance(created_at, datetime.datetime):
        return created_at.strftime("%Y-%m-%d")
    return datetime.datetime.fromtimestamp(created_at).strftime("%Y-%m-%d")


def _last_announced_date(session: Session) -> str:
    # Scan only LLM-visible history so a date reminder compacted away is re-announced.
    for item in reversed(session.get_llm_history()):
        if isinstance(item, message.DeveloperMessage):
            for part in item.parts:
                if isinstance(part, message.TextPart):
                    match = _DATE_DELTA_RE.search(part.text)
                    if match:
                        return match.group(1)
    return session_baseline_date(session.created_at)


async def env_delta_attachment(session: Session) -> message.DeveloperMessage | None:
    """Emit a trailing date delta only when wall-clock date advances past the frozen baseline."""
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    if today == _last_announced_date(session):
        return None
    return message.DeveloperMessage(
        parts=message.text_parts_from_str(f"<system-reminder>Current date is now {today}.</system-reminder>"),
        attachment_position="append",
    )
