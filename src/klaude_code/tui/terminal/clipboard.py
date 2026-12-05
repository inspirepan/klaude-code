"""Copy text through the system clipboard or the connected terminal."""

import base64
import os
import subprocess
import sys
from typing import TextIO

from klaude_code.tui.terminal.notifier import resolve_stream

# 74 KiB of UTF-8 leaves room for the OSC and tmux framing under 100 KiB.
_OSC52_MAX_BYTES = 74 * 1024


def copy_text(text: str, *, stream: TextIO | None = None) -> bool:
    """Copy through OSC 52 on SSH sessions, or local clipboard with OSC 52 fallback."""
    platform = sys.platform
    is_ssh = bool(os.getenv("SSH_CONNECTION") or os.getenv("SSH_TTY"))
    if is_ssh:
        if emit_osc52(text, stream=stream):
            return True
        has_forwarded_display = platform.startswith("linux") and bool(
            os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")
        )
        return has_forwarded_display and _copy_local(text, platform)
    if _copy_local(text, platform):
        return True
    return emit_osc52(text, stream=stream)


def _copy_local(text: str, platform: str) -> bool:
    match platform:
        case "darwin":
            commands = (("pbcopy",),)
        case "win32":
            commands = (("clip",),)
        case _:
            commands = (("wl-copy",), ("xclip", "-selection", "clipboard"), ("xsel", "--clipboard", "--input"))

    try:
        data = text.encode("utf-16" if platform == "win32" else "utf-8")
    except UnicodeEncodeError:
        return False

    for command in commands:
        try:
            subprocess.run(
                command, input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=1
            )
        except (OSError, subprocess.SubprocessError):
            continue
        return True
    return False


def _tmux_allows_passthrough() -> bool:
    """Return True only when tmux explicitly enables DCS passthrough."""
    try:
        result = subprocess.run(
            ("tmux", "show-options", "-gv", "allow-passthrough"),
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=True,
            timeout=0.5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.stdout.strip().lower() in {"on", "all"}


def emit_osc52(text: str, *, stream: TextIO | None = None) -> bool:
    """Write OSC 52 for up to 74 KiB of UTF-8. Return whether it was written."""
    if os.getenv("KLAUDE_OSC52", "").strip().lower() in {"0", "off", "false"}:
        return False
    if sys.platform == "win32" or os.getenv("TERM", "").lower() in {"", "dumb"}:
        return False
    if len(text) > _OSC52_MAX_BYTES:
        return False

    output = resolve_stream(stream)
    try:
        if not output.isatty():
            return False
        data = text.encode("utf-8")
        if len(data) > _OSC52_MAX_BYTES:
            return False
        payload = base64.b64encode(data).decode("ascii")
        sequence = f"\033]52;c;{payload}\a"
        if os.getenv("TMUX") and _tmux_allows_passthrough():
            sequence = f"\033Ptmux;\033{sequence}\033\\"
        output.write(sequence)
        output.flush()
    except (OSError, ValueError):
        return False
    return True
