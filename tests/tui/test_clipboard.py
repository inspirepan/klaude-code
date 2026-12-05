import base64
import io
import subprocess
from unittest.mock import Mock

import pytest

from klaude_code.tui.input.key_bindings import copy_to_clipboard
from klaude_code.tui.terminal import clipboard, tty_state


class FakeTTY(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def clipboard_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SSH_CONNECTION", "SSH_TTY", "DISPLAY", "WAYLAND_DISPLAY", "TMUX", "KLAUDE_OSC52"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(clipboard.sys, "platform", "linux")


@pytest.mark.parametrize(
    ("platform", "command", "encoding"), [("darwin", "pbcopy", "utf-8"), ("win32", "clip", "utf-16")]
)
def test_copies_to_platform_clipboard(
    monkeypatch: pytest.MonkeyPatch, platform: str, command: str, encoding: str
) -> None:
    monkeypatch.setattr(clipboard.sys, "platform", platform)
    copy = Mock()
    monkeypatch.setattr(clipboard.subprocess, "run", copy)
    stream = FakeTTY()

    assert clipboard.copy_text("你好", stream=stream)
    assert copy.call_args.args == ((command,),)
    assert copy.call_args.kwargs["input"] == "你好".encode(encoding)
    assert stream.getvalue() == ""


def test_linux_tries_other_clipboards_when_the_first_two_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DISPLAY", ":0")
    copy = Mock(side_effect=[FileNotFoundError(), subprocess.CalledProcessError(1, "xclip"), None])
    monkeypatch.setattr(clipboard.subprocess, "run", copy)
    stream = FakeTTY()

    assert clipboard.copy_text("local", stream=stream)
    assert [call.args[0] for call in copy.call_args_list] == [
        ("wl-copy",),
        ("xclip", "-selection", "clipboard"),
        ("xsel", "--clipboard", "--input"),
    ]
    assert stream.getvalue() == ""


def test_ssh_macos_prefers_osc52_over_remote_pbcopy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(clipboard.sys, "platform", "darwin")
    monkeypatch.setenv("SSH_CONNECTION", "remote")
    copy = Mock()
    monkeypatch.setattr(clipboard.subprocess, "run", copy)
    stream = FakeTTY()

    assert clipboard.copy_text("remote-text", stream=stream)
    copy.assert_not_called()
    assert stream.getvalue() == "\033]52;c;cmVtb3RlLXRleHQ=\a"


def test_ssh_linux_falls_back_to_forwarded_display_when_osc52_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "remote")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("KLAUDE_OSC52", "off")
    copy = Mock(side_effect=[FileNotFoundError(), None])
    monkeypatch.setattr(clipboard.subprocess, "run", copy)
    stream = FakeTTY()

    assert clipboard.copy_text("forwarded", stream=stream)
    assert [call.args[0] for call in copy.call_args_list] == [
        ("wl-copy",),
        ("xclip", "-selection", "clipboard"),
    ]
    assert stream.getvalue() == ""


@pytest.mark.parametrize("ssh_var", ["SSH_CONNECTION", "SSH_TTY"])
def test_headless_ssh_copies_through_terminal_without_trying_local_clipboard(
    monkeypatch: pytest.MonkeyPatch, ssh_var: str
) -> None:
    monkeypatch.setenv(ssh_var, "remote")
    copy = Mock()
    monkeypatch.setattr(clipboard.subprocess, "run", copy)
    stream = FakeTTY()

    assert clipboard.copy_text("你好\n", stream=stream)
    copy.assert_not_called()
    assert stream.getvalue() == "\033]52;c;5L2g5aW9Cg==\a"


def test_failed_local_copy_falls_back_to_tmux_osc52_based_on_passthrough(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TMUX", "/tmp/tmux,1,0")

    def run_with_passthrough(cmd: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if cmd[0] == "tmux":
            return subprocess.CompletedProcess(cmd, 0, stdout="on\n", stderr="")
        raise FileNotFoundError

    monkeypatch.setattr(clipboard.subprocess, "run", run_with_passthrough)
    stream_on = FakeTTY()
    assert clipboard.copy_text("abc", stream=stream_on)
    assert stream_on.getvalue() == "\033Ptmux;\033\033]52;c;YWJj\a\033\\"

    def run_without_passthrough(cmd: tuple[str, ...], **kwargs: object) -> subprocess.CompletedProcess[str]:
        del kwargs
        if cmd[0] == "tmux":
            return subprocess.CompletedProcess(cmd, 0, stdout="off\n", stderr="")
        raise FileNotFoundError

    monkeypatch.setattr(clipboard.subprocess, "run", run_without_passthrough)
    stream_off = FakeTTY()
    assert clipboard.copy_text("abc", stream=stream_off)
    assert stream_off.getvalue() == "\033]52;c;YWJj\a"


def test_tui_clipboard_uses_osc52_on_headless_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSH_CONNECTION", "remote")
    stream = FakeTTY()
    monkeypatch.setattr(clipboard.sys, "__stdout__", stream)

    assert copy_to_clipboard("abc")
    assert stream.getvalue() == "\033]52;c;YWJj\a"

    monkeypatch.setenv("KLAUDE_OSC52", "off")
    assert not copy_to_clipboard("abc")
    assert stream.getvalue() == "\033]52;c;YWJj\a"


@pytest.mark.parametrize("setting", ["0", "OFF", " false "])
def test_osc52_opt_out_leaves_local_copy_available(monkeypatch: pytest.MonkeyPatch, setting: str) -> None:
    monkeypatch.setenv("KLAUDE_OSC52", setting)
    copy = Mock(side_effect=FileNotFoundError)
    monkeypatch.setattr(clipboard.subprocess, "run", copy)
    stream = FakeTTY()

    assert not clipboard.copy_text("abc", stream=stream)
    assert not clipboard.emit_osc52("abc", stream=stream)
    copy.side_effect = None
    assert clipboard.copy_text("abc", stream=stream)
    assert stream.getvalue() == ""


def test_osc52_caps_utf8_payload_without_truncating() -> None:
    stream = FakeTTY()
    text = "é" * (37 * 1024)

    assert clipboard.emit_osc52(text, stream=stream)
    payload = stream.getvalue().removeprefix("\033]52;c;").removesuffix("\a")
    assert base64.b64decode(payload).decode() == text
    assert not clipboard.emit_osc52(text + "é", stream=stream)
    assert stream.getvalue() == f"\033]52;c;{payload}\a"


def test_osc52_respects_terminal_support(monkeypatch: pytest.MonkeyPatch) -> None:
    redirected = io.StringIO()
    assert not clipboard.emit_osc52("abc", stream=redirected)
    assert redirected.getvalue() == ""

    tty = FakeTTY()
    monkeypatch.setenv("TERM", "dumb")
    assert not clipboard.emit_osc52("abc", stream=tty)
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(clipboard.sys, "platform", "win32")
    assert not clipboard.emit_osc52("abc", stream=tty)
    assert tty.getvalue() == ""


def test_osc52_serializes_with_in_flight_scrollback(monkeypatch: pytest.MonkeyPatch) -> None:
    original = FakeTTY()
    patched = FakeTTY()
    monkeypatch.setattr(clipboard.sys, "__stdout__", original)
    monkeypatch.setattr(clipboard.sys, "stdout", patched)

    assert clipboard.emit_osc52("a")
    tty_state.push_scrollback_cycle()
    try:
        assert clipboard.emit_osc52("b")
    finally:
        tty_state.pop_scrollback_cycle()

    assert original.getvalue() == "\033]52;c;YQ==\a"
    assert patched.getvalue() == "\033]52;c;Yg==\a"


def test_osc52_returns_false_on_closed_stream() -> None:
    stream = FakeTTY()
    stream.close()

    assert not clipboard.emit_osc52("abc", stream=stream)
