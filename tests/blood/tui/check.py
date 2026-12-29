# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Exercise the Blood TUI in real, isolated tmux PTYs with a loopback-only model."""

from __future__ import annotations

import base64
import json
import os
import select
import shlex
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from tests.blood.process.fixture import Model

ROOT = Path(__file__).resolve().parents[3]
START = {
    "model": "local-fake",
    "model_label": "Local Test",
    "provider_name": "localhost",
    "models": [
        {"selector": "local-fake", "model_label": "Local Test", "provider_name": "localhost"},
        {
            "selector": "local-mini",
            "model_label": "Local Mini",
            "provider_name": "localhost",
            "supported_efforts": ["low", "medium", "high"],
            "default_effort": "medium",
            "supported_speeds": ["fast"],
        },
    ],
    "skills": [{"name": "klaude-config"}, {"name": "klaude-session-logs"}],
    "sessions": [{"id": "locked", "active": True, "title": "Busy"}, {"id": "ok", "title": "Available"}],
}


def build(stage: Path) -> Path:
    if binary := os.environ.get("TUI_DRIVER"):
        return Path(binary).resolve()
    binary = stage / "driver"
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", Path(__file__).with_name("driver.blood"), binary, "tui"],
        check=True,
        timeout=180,
    )
    return binary


def helper(stage: Path, name: str, body: str) -> None:
    path = stage / "bin" / name
    path.write_text("#!/bin/sh\nset -eu\n" + body + "\n")
    path.chmod(0o700)


class Terminal:
    def __init__(self, stage: Path, binary: Path) -> None:
        self.stage = stage
        self.binary = binary
        self.socket = str(stage / "tmux")
        self.target = ""
        self.home = stage
        self.consumed = 0

    def tmux(self, *args: str, check: bool = True) -> str:
        return subprocess.run(
            ["tmux", "-S", self.socket, "-f", "/dev/null", *args],
            check=check,
            capture_output=True,
            text=True,
            timeout=5,
            env={"PATH": os.environ["PATH"], "LANG": "en_US.UTF-8", "HOME": str(self.stage)},
        ).stdout

    def screen(self) -> str:
        return self.tmux("capture-pane", "-p", "-t", self.target)

    def save(self, name: str) -> str:
        text = self.screen()
        (self.home / f"{name}.screen").write_text(text)
        return text

    def wait(self, ready: Callable[[], bool]) -> None:
        end = time.monotonic() + 5
        while time.monotonic() < end:
            if ready():
                return
            time.sleep(0.025)
        raise AssertionError(f"Timed out in {self.target}\n{self.screen()}")

    def expect(self, text: str) -> None:
        self.wait(lambda: text in self.screen())

    def keys(self, *keys: str) -> None:
        self.tmux("send-keys", "-t", self.target, *keys)

    def send(self, text: str) -> None:
        self.tmux("send-keys", "-t", self.target, "-l", "--", text)

    def paste(self, text: str) -> None:
        self.send("\x1b[200~" + text + "\x1b[201~")

    def events(self, *events: dict[str, Any]) -> None:
        path = self.home / "events.json"
        temp = self.home / "tmp"
        temp.write_text(json.dumps(events))
        temp.replace(path)
        self.wait(lambda: not path.exists())

    def status(self, **fields: Any) -> None:
        self.events({"type": "status", "data": fields})

    def action(self, kind: str, **fields: Any) -> dict[str, Any]:
        path = self.home / "actions.jsonl"
        self.wait(lambda: path.exists() and len(path.read_text().splitlines()) > self.consumed)
        value: dict[str, Any] = json.loads(path.read_text().splitlines()[self.consumed])
        self.consumed += 1
        assert value["type"] == kind and all(value.get(k) == v for k, v in fields.items()), (kind, fields, value)
        return value

    def flags(self) -> str:
        return self.tmux(
            "display-message", "-t", self.target, "-p", "#{alternate_on}:#{mouse_button_flag}:#{mouse_sgr_flag}"
        ).strip()

    def launch(
        self, name: str, *args: str, home: Path | None = None, app: str = "tmux", tty_stdin: bool = False, **init: Any
    ) -> None:
        self.target = name
        self.consumed = 0
        self.home = home or self.stage / name
        (self.home / "work").mkdir(exist_ok=True, parents=True)
        (self.home / "start.json").write_text(json.dumps({**START, **init}))
        command = shlex.join(
            [
                str(self.stage / "bin" / "run"),
                str(self.home),
                str(self.stage / "bin"),
                app,
                str(self.binary),
                *args,
            ]
        )
        if tty_stdin:
            command += " </dev/tty"
        self.tmux("new-session", "-d", "-x", "100", "-y", "30", "-s", self.target, command)
        if args:
            return
        self.expect("Klaude Code")
        self.expect("enter to send")
        expected = "1:1:1" if init.get("alt_screen", True) else "0:0:0"
        assert self.flags() == expected, self.flags()
        self.save("entry")

    def send_signal(self, sig: signal.Signals) -> None:
        pid = int((self.home / "driver.pid").read_text())
        assert pid > 1
        os.kill(pid, sig)

    def peer(self, method: str = "info", session: str = "") -> dict[str, Any]:
        [record] = self.home.glob(".klaude/run/peers/*.json")
        identity = json.loads(record.read_text())
        assert identity["pid"] == int((self.home / "driver.pid").read_text())
        request = {"token": identity["token"], "method": method, "session_id": session, "summary": True}
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(2)
            client.connect(identity["socket_path"])
            client.sendall((json.dumps(request) + "\n").encode())
            with client.makefile("rb") as stream:
                response: dict[str, Any] = json.loads(stream.readline())["result"]
        if method == "info":
            assert response["id"] == identity["id"]
        else:
            assert response["ok"]
        return response

    def verify_exit(self, *, alternate: bool = True, banner: str = "", session: str = "") -> None:
        self.expect("AFTER-KLAUDE")
        self.expect("TERMIOS-RESTORED")
        assert self.flags() == "0:0:0"
        text = self.save("restored")
        assert (self.home / "before.stty").read_bytes() == (self.home / "after.stty").read_bytes()
        notice = [f"Session ID: {session}", f"Resume with: klaude -r {session[:4]}"] if session else []
        if notice:
            assert "\n".join(notice) in text and text.count("Resume with:") == 1, text
        else:
            assert "Session ID:" not in text and "Resume with:" not in text, text
        if alternate:
            expected = ["BEFORE-KLAUDE", *([banner] if banner else []), *notice, "AFTER-KLAUDE", "TERMIOS-RESTORED"]
            assert text.splitlines()[: len(expected)] == expected, text
        print(f"{self.target}: terminal restored")


def disconnect_run(t: Terminal, home: Path, *, hangup: bool, session: str = "") -> bytes:
    # Separate PTYs keep output readable after hanging up the input master.
    env = {
        "PATH": f"{t.stage}/bin:/usr/bin:/bin",
        "HOME": str(home),
        "KLAUDE_ASSETS": str(t.stage / "assets"),
        "LANG": "en_US.UTF-8",
        "TERM": "xterm-256color",
        "SHELL": "/bin/bash",
    }
    argv = [str(t.binary), *(["-r", session] if session else [])]
    source, reader = os.openpty()
    receiver, writer = os.openpty()
    try:
        cwd = home / "work" if session else home
        with subprocess.Popen(argv, stdin=reader, stdout=writer, stderr=writer, cwd=cwd, env=env) as process:
            try:
                data = b""
                deadline = time.monotonic() + 5
                while b"enter to send" not in data:
                    assert time.monotonic() < deadline and select.select([receiver], [], [], 5)[0], data
                    data += os.read(receiver, 65536)
                if hangup:
                    os.close(source)
                    source = -1
                else:
                    os.write(source, b"\x04")
                deadline = time.monotonic() + 5
                while process.poll() is None and time.monotonic() < deadline:
                    if select.select([receiver], [], [], 0.05)[0]:
                        data += os.read(receiver, 65536)
                assert process.wait(timeout=1) == 0
                while select.select([receiver], [], [], 0)[0]:
                    data += os.read(receiver, 65536)
                assert b"\x1b[?1049h" in data and b"\x1b[?1049l" in data
                return data
            finally:
                if process.poll() is None:
                    process.kill()
    finally:
        for fd in (source, reader, receiver, writer):
            if fd >= 0:
                os.close(fd)


def disconnected(t: Terminal) -> None:
    home = t.stage / "disconnected"
    home.mkdir()
    (home / "start.json").write_text(json.dumps(START))
    for name in ("eof", "ctrl-d"):
        disconnect_run(t, home, hangup=name == "eof")
        action = json.loads((home / "actions.jsonl").read_text())
        assert action == ({"type": "exit", "eof": True} if name == "eof" else {"type": "exit"}), action
        (home / f"{name}.json").write_text(json.dumps(action))
    print("disconnect: TTY hangup distinguished from Ctrl-D")


def scroll(t: Terminal, *, rex: bool = False) -> None:
    t.launch("viewport-rex" if rex else "viewport", app="rex" if rex else "tmux")
    text = "  \n".join(f"row {i + 1} 终端测试" for i in range(75))
    t.events({"type": "history", "data": [{"type": "assistant", "text": text}]})
    t.expect("row 75")
    t.keys("PPage")
    t.expect("lines below")
    before = int(t.screen().splitlines()[0].split()[1])
    t.send("\x1b[<64;1;5M")
    anchor = f"row {before - 3} 终端测试"
    t.wait(lambda: t.screen().splitlines()[0].strip() == anchor)
    t.save("scrolled")
    clipboard = t.home / "clipboard.txt"
    drag = "\x1b[<0;10;1M\x1b[<32;17;1M\x1b[<0;17;1m"
    t.send(drag)
    t.expect("⌘C / ctrl-c to copy" if rex else "ctrl-c to copy")
    t.keys("Escape")
    t.wait(lambda: "to copy" not in t.screen())
    t.send(drag)
    t.expect("ctrl-c to copy")
    assert not clipboard.exists()
    t.status(busy=True)
    t.events({"type": "text", "text": "live content"})
    assert t.screen().splitlines()[0].strip() == anchor
    if rex:
        t.send("\x1b[99;9u")
    else:
        t.keys("C-c")
    t.wait(lambda: clipboard.exists() and clipboard.read_text() == "终端测试")
    t.expect("Copied selection (4 chars)")
    if rex:
        t.send("draft\x1b[99;9u!")
        t.expect("❯ draft!")
        assert not (t.home / "actions.jsonl").exists()
        t.keys("C-x")
    t.tmux("resize-window", "-t", t.target, "-x", "54", "-y", "18")
    t.wait(lambda: len(t.screen().splitlines()) == 18)
    t.keys("编辑", "Home", "a", "End", "b")
    t.expect("a编辑b")
    assert t.save("resized").splitlines()[0].strip() == anchor
    t.send("\x1b[1;5F")
    t.expect("live content")
    t.events({"type": "text", "text": " + tail"})
    t.expect("live content + tail")
    t.save("following")
    t.send("\x1d")
    t.wait(lambda: t.flags() == "1:0:0")
    t.send("\x1d")
    t.wait(lambda: t.flags() == "1:1:1")
    t.status(busy=False)
    t.keys("C-x", "C-d")
    t.verify_exit()


def model_scroll(t: Terminal) -> None:
    t.launch("model-scroll", app="rex")
    t.keys("C-l")
    t.expect("→   Local Test")

    def anchors() -> list[int]:
        lines = t.screen().splitlines()
        return [next(i for i, line in enumerate(lines) if text in line) for text in ("❯", "Switch Model", "Keyboard:")]

    before = anchors()
    down = "\x1b[<65;20;24M"
    up = "\x1b[<64;20;24M"
    t.send(down * 2)
    t.expect("→   Local Mini")
    assert anchors() == before
    t.send(up * 2)
    t.expect("→   Local Test")
    assert anchors() == before
    t.send(down)
    t.expect("→   Local Mini")
    # Clicking a different row must neither select nor submit it.
    row = next(i + 1 for i, line in enumerate(t.screen().splitlines()) if "Local Test" in line)
    t.send(f"\x1b[<0;10;{row}M\x1b[<0;10;{row}m")
    t.keys("Enter")
    t.action("command", name="model", args="local-mini", save_default=False)
    t.keys("C-l")
    t.expect("Switch Model")
    t.send(down)
    t.keys("Escape")
    t.expect("enter to send")
    t.keys("C-d")
    t.action("exit")
    t.verify_exit()


def sample_png(width: int, height: int) -> bytes:
    def chunk(kind: bytes, payload: bytes) -> bytes:
        return struct.pack("!I", len(payload)) + kind + payload + struct.pack("!I", zlib.crc32(kind + payload))

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack("!2I5B", width, height, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress((b"\x00" + b"\x33\x66\xff" * width) * height))
        + chunk(b"IEND", b"")
    )


def graphics(t: Terminal) -> None:
    image = sample_png(180, 720)
    for alternate in (True, False):
        t.launch("graphics" if alternate else "graphics-inline", app="rex", alt_screen=alternate)
        png = t.home / "sample.png"
        png.write_bytes(image)
        log = t.home / "graphics.tty"
        t.tmux("pipe-pane", "-O", "-t", t.target, f"cat > {shlex.quote(str(log))}")
        t.events({"type": "assistant", "text": f"![blue]({png})"})
        t.wait(lambda log=log: log.exists() and base64.b64encode(image) in log.read_bytes())
        trace = log.read_bytes()
        assert b"\x1b_Ga=T,f=100,i=" in trace
        if alternate:
            assert b",c=50,r=25,C=1,y=540,h=180," in trace
            t.keys("PPage")
            t.wait(lambda log=log: b"\x1b_Ga=p,i=" in log.read_bytes())
            assert log.read_bytes().count(base64.b64encode(image)) == 1
            t.events({"type": "history", "data": [{"type": "assistant", "text": "next session"}]})
            t.expect("next session")
            t.wait(lambda log=log: b"\x1b_Ga=d,d=I,i=" in log.read_bytes())
        else:
            assert b",c=50,r=100,C=1," in trace
        t.keys("C-d")
        t.verify_exit(alternate=alternate)


def editor(t: Terminal) -> None:
    t.launch("editor")
    t.send("?")
    t.expect("Input & Editing")
    t.keys("Escape")
    t.wait(lambda: "Input & Editing" not in t.screen())
    t.tmux("resize-window", "-t", t.target, "-x", "72", "-y", "12")
    t.send("?")
    t.expect("Input & Editing")
    t.expect("pgup / pgdn")
    t.keys("NPage", "NPage", "NPage")
    t.expect("toggle native selection")
    t.save("short-help")
    t.keys("PPage", "PPage", "PPage")
    t.expect("Input & Editing")
    t.keys("Escape")
    t.expect("enter to send")
    t.tmux("resize-window", "-t", t.target, "-x", "100", "-y", "30")
    t.send("/stale existing")
    t.keys("Home", "Right", "Right", "Right", "Right", "Tab")
    t.expect("❯ /status existing")
    t.keys("C-x")
    t.send("／model")
    t.keys("C-z")
    t.expect("❯ ／model^Z")
    t.keys("Enter")
    t.action("submit", text="／model\x1a")
    t.send("！echo Chinese")
    t.expect("(bash mode)")
    t.keys("Enter")
    t.action("submit", text="!echo Chinese")
    t.send("录入")
    t.send("\x1b[0;1;20013:25991u")
    t.keys("C-j", "abc", "Enter")
    t.action("submit", text="录入中文\nabc")
    t.send("/sta")
    t.expect("Show session status")
    t.keys("Enter")
    t.action("command", name="status")
    t.send("中👩‍💻é")
    t.keys("BSpace", "BSpace")
    t.send("\x1b[13;2u")
    t.keys("second", "C-x", "C-_", "Enter")
    t.action("submit", text="中\nsecond", delivery="steer")
    t.keys("C-r")
    t.expect("Search input history")
    t.keys("second", "Enter")
    t.expect("❯ 中")
    t.send("\x1b\r")
    t.action("submit", text="中\nsecond", delivery="follow_up")
    t.send("草稿👨‍👩‍👧‍👦")
    t.keys("Left", "C-r", "second", "Enter", "C-_", "x", "Enter")
    t.action("submit", text="草稿x👨‍👩‍👧‍👦")
    t.send("临时")
    t.keys("Up", "edited", "Up", "Down", "Down")
    t.expect("❯ edited草稿x")
    t.keys("Down", "Enter")
    t.action("submit", text="临时")
    t.keys("C-l")
    t.expect("Switch Model")
    t.keys("Down", "Right", "Tab", "C-s")
    t.action("command", name="model", args="local-mini:high:fast", save_default=True)
    t.keys("BTab")
    t.action("command", name="cycle-effort")
    t.keys("edit", "Left", "C-g")
    t.expect("edit via editor")
    t.keys("C-_", "!", "Enter")
    t.action("submit", text="edi!t")
    t.keys("edit", "C-g")
    t.expect("edit via editor")
    t.keys("Enter")
    t.action("submit", text="edit via editor")
    t.keys("C-c", "C-c")
    t.verify_exit()


def remote_clipboard(t: Terminal) -> None:
    t.launch("remote-copy", app="ssh-test")
    log = t.home / "clipboard.tty"
    t.tmux("set-option", "-g", "allow-passthrough", "on")
    try:
        t.tmux("pipe-pane", "-O", "-t", t.target, f"cat > {shlex.quote(str(log))}")
        sample = "remote 复制"
        t.events({"type": "assistant", "text": sample})
        t.keys("/copy 1", "Enter")
        encoded = base64.b64encode(sample.encode())
        expected = b"\x1bPtmux;\x1b\x1b]52;c;" + encoded + b"\x07\x1b\\"
        t.wait(lambda: log.is_file() and expected in log.read_bytes())
        assert not (t.home / "clipboard.txt").exists()
    finally:
        t.tmux("set-option", "-g", "allow-passthrough", "off")
    t.keys("C-d")
    t.verify_exit()


def path_index(t: Terminal) -> None:
    t.launch("files")
    root = t.home / "work"
    (root / "src/nested").mkdir(parents=True)
    (root / "src/nested/配置说明.txt").write_text("work")
    for name in ("node_modules", ".venv", "tests"):
        (root / name).mkdir()
    (root / "zfolder words").mkdir()
    (root / "zfolder words/config.md").write_text("test")
    shared = t.home / "shared"
    shared.mkdir()
    (shared / "report.md").write_text("test")
    (root / "zlink").symlink_to(shared, target_is_directory=True)
    (root / "Project@V1.txt").write_text("test")
    (root / "README.md").write_text("work")
    (root / ".hidden").write_text("hidden")
    env = {"HOME": str(t.home), "PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1"}
    assert (
        subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], cwd=root, env=env, capture_output=True).returncode
        != 0
    )
    t.send("@")
    t.expect("→ src/")
    assert "nested" not in t.save("immediate") and "node_modules" not in t.screen()
    t.keys("Tab")
    t.expect("→ src/nested/")
    t.keys("C-x")
    t.send('@"zfold')
    t.expect("→ zfolder words/")
    t.keys("Tab")
    t.expect("→ zfolder words/config.md")
    t.keys("Tab", "Enter")
    t.action("submit", text='@"zfolder words/config.md" ')
    t.send("查@配说")
    t.expect("src/nested/配置说明.txt")
    t.keys("Tab", "Enter")
    t.action("submit", text="查@src/nested/配置说明.txt ")
    t.send("@zlink")
    t.expect("→ zlink/")
    t.keys("Tab")
    t.expect("→ zlink/report.md")
    t.send("rep")
    t.expect("❯ @zlink/rep")
    t.expect("→ zlink/report.md")
    t.keys("Tab", "Enter")
    t.action("submit", text="@zlink/report.md ")
    for query, path in (
        ("../shared/rep", "../shared/report.md"),
        (f"{shared}/rep", f"{shared}/report.md"),
        ("Project@V", "Project@V1.txt"),
    ):
        t.send(f"@{query}")
        t.expect(f"→ {path}")
        t.keys("Tab", "Enter")
        t.action("submit", text=f"@{path} ")
    t.keys("C-d")
    t.verify_exit()

    t.launch("gitfiles")
    root = t.home / "work"
    child = root / "child"
    child.mkdir()

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=root, env=env, check=True, capture_output=True)

    git("init", "-q")
    (root / "fixture-ignored.txt").write_text("ignore")
    (root / "fixture-tracked.txt").write_text("tracked")
    (root / "fixture-new.txt").write_text("new")
    (root / "tracked-link").symlink_to(child, target_is_directory=True)
    (root / "new-link").symlink_to(child, target_is_directory=True)
    git("add", "fixture-tracked.txt", "tracked-link")
    (root / ".gitignore").write_text("fixture-ignored.txt\nfixture-tracked.txt\n")
    git("-C", "child", "init", "-q")
    (child / "fixture-deep.txt").write_text("deep")
    git("-C", "child", "add", "fixture-deep.txt")
    (root / ".gitmodules").write_text('[submodule "child"]\n\tpath = child\n\turl = ./child\n')
    git("add", ".gitmodules")
    git("config", "submodule.child.active", "true")
    git("update-index", "--add", "--cacheinfo", "160000," + "1" * 40 + ",child")
    t.send("@fixture")
    t.expect("child/fixture-deep.txt")
    screen = t.save("tracked")
    assert "fixture-new.txt" in screen and "fixture-tracked.txt" in screen and "fixture-ignored.txt" not in screen
    t.keys("C-x")
    t.send("@link")
    t.expect("→ new-link/")
    t.expect("tracked-link/")
    t.keys("Tab")
    t.expect("→ new-link/fixture-deep.txt")
    t.keys("C-x", "C-d")
    t.verify_exit()


def attachments(t: Terminal) -> None:
    t.launch("attachments")
    folder = t.home / "work"
    (folder / "two words.txt").write_text("test")
    (folder / "photo.jpg").write_bytes(b"image")
    (folder / "linked.jpg").symlink_to("photo.jpg")
    t.send("查@two")
    t.expect("two words.txt")
    t.keys("Tab", "Enter")
    t.action("submit", text='查@"two words.txt" ')
    t.paste(f'{folder}/two\\ words.txt "{folder}/photo.jpg"')
    t.keys("Enter")
    t.action("submit", text='@"two words.txt" [image photo.jpg] ', images=[str(folder / "photo.jpg")])
    t.paste(f"{(folder / 'two words.txt').as_uri()}?raw=1#L2 {(folder / 'linked.jpg').as_uri()}#preview")
    t.keys("Enter")
    t.action("submit", text='@"two words.txt" [image linked.jpg] ', images=[str(folder / "linked.jpg")])
    caption = "看图 [image photo.jpg]\n--- split ---\n再总结"
    t.paste(caption)
    t.send("\x1b\r")
    t.action("submit", text=caption, images=[str(folder / "photo.jpg")], delivery="follow_up")
    t.paste("单条\n--- split ---")
    t.keys("Enter")
    t.action("submit", text="单条\n--- split ---", delivery="steer")
    t.paste("第一条\n--- split ---\n第二条")
    t.send("\x1b\r")
    for index, text in enumerate(("第一条", "第二条")):
        part = t.action("submit", text=text, delivery="follow_up", queued_edit=False)
        assert part.get("continuation", False) is (index > 0)
    t.paste("x" * 8192)
    t.expect("[paste #1 · 8192 chars]")
    t.keys("Enter")
    action = t.action("submit")
    pasted = next((t.home / ".klaude/tmp").glob("paste-*.txt"))
    assert str(pasted) in action["text"] and pasted.read_text() == "x" * 8192
    t.keys("C-v")
    t.expect("[image:")
    t.keys("Enter")
    action = t.action("submit")
    assert Path(action["images"][0]).read_bytes() == b"clipboard-image"
    t.send("/exit")
    t.keys("Enter")
    t.verify_exit()


def paste_draft(t: Terminal) -> None:
    t.launch("paste-draft")
    t.status(busy=True)
    t.send("看")
    payload = "\r\n".join(f"第{i}行\t👩🏽‍💻" for i in range(20))
    t.paste(payload)
    t.expect("❯ 看[paste #1 · +20 lines]")
    t.keys("Left", "Left")
    t.expect("paste-")
    t.save("expanded")
    t.keys("Right", "BSpace")
    t.wait(lambda: "[paste #" not in t.screen())
    t.keys("C-_", "Right", "Escape")
    t.action("interrupt")
    t.status(busy=False)
    t.expect("❯ 看[paste #1 · +20 lines]")
    t.send_signal(signal.SIGTERM)
    t.verify_exit()
    draft = next(t.home.glob(".klaude/projects/*/input/drafts/test-session.txt"))
    original = next(t.home.glob(".klaude/tmp/paste-*.txt"))
    assert str(original) in draft.read_text()
    assert original.read_text() == payload.replace("\r\n", "\n").replace("\t", "    ")
    (t.home / "actions.jsonl").rename(t.home / "before-resume.jsonl")

    t.launch("paste-resume", home=t.home)
    t.expect("❯ 看[paste #1 · +20 lines]")
    t.paste("文" * 2000)
    t.expect("[paste #2 · 2000 chars]")
    second = next(p for p in t.home.glob(".klaude/tmp/paste-*.txt") if p != original)
    assert second.read_text() == "文" * 2000
    t.send("\x1b\r")
    sent = t.action("submit", delivery="follow_up")["text"]
    assert sent.startswith("看\n") and "[paste #" not in sent
    assert sent.count(str(original)) == sent.count(str(second)) == 1
    assert sent.index(str(original)) < sent.index(str(second)) and not draft.exists()
    t.keys("Up", "Enter")
    t.action("submit", text=sent, delivery="steer")
    assert draft.parents[1].joinpath("input_history.txt").read_text().count(str(original)) == 1
    t.keys("C-d")
    t.verify_exit()


def interactions(t: Terminal) -> None:
    t.launch("requests")
    t.status(busy=True, queue=[{"text": "early"}, {"text": "late", "delivery": "follow_up"}])
    t.expect("Next step: 1 · Task end: 1")
    t.keys("Up")
    t.action("dequeue", draft="")
    t.expect("early")
    t.expect("late")
    t.keys("C-x", "Tab", "why", "Enter")
    t.action("command", name="btw", args="why")
    for name in ("login", "logout", "config", "model local-mini", "new", "rewind"):
        t.keys(f"/{name} ", "Enter")
    t.expect("This command cannot be queued")
    for name in ("status", "context", "tasks list", "stop"):
        t.keys(f"/{name} ", "Enter")
        command, _, args = name.partition(" ")
        t.action("command", name=command, args=args)
    t.send("draft")
    t.expect("❯ draft")
    question = {
        "id": "q1",
        "question": "Which one?",
        "options": [{"id": "a", "label": "Apple"}, {"id": "b", "label": "Berry"}],
    }
    t.status(pending_request={"request_id": "req", "payload": {"kind": "ask_user_question", "questions": [question]}})
    t.expect("Which one?")
    t.keys("Down", "Enter")
    event = t.action("respond", request_id="req", action="option", option=2)
    assert event["response"]["payload"]["answers"] == [{"question_id": "q1", "selected_option_ids": ["b"]}]
    t.expect("❯ draft")
    t.send("\x1b[119;5:3u\x1b[42;80R")
    t.keys("C-c")
    t.action("interrupt")
    t.status(busy=False, pending_request=None)
    t.events({"type": "suspend"})
    t.verify_exit()
    draft = next((t.home / ".klaude/projects").glob("*/input/drafts/test-session.txt"))
    assert draft.read_text() == "draft" and draft.stat().st_mode & 0o777 == 0o600
    t.launch("resume", home=t.home)
    t.expect("❯ draft")
    t.keys("C-x", "C-d")
    t.verify_exit()
    assert not draft.exists()


def menus(t: Terminal) -> None:
    t.launch(
        "menus",
        login_providers=[
            {"provider": "chatgpt", "title": "ChatGPT Subscription [OAuth]"},
            {"provider": "TEST_API_KEY", "title": "Test [TEST_API_KEY]"},
        ],
        logout_providers=[{"provider": "chatgpt", "title": "ChatGPT Subscription [OAuth] ✓ logged in"}],
        providers=[{"name": "Demo", "source": "custom", "model_count": 3, "disabled": False}],
        search_providers=[
            {"name": "Alpha", "enabled": True, "has_api_key": True},
            {"name": "Beta", "enabled": True, "has_api_key": False},
        ],
        subagents=[
            {"id": "__fast__", "label": "fast", "description": "inherit from main agent"},
            {"id": "Explorer", "label": "Explorer", "selector": "local-fake"},
        ],
    )
    t.keys("/login ", "Enter")
    t.expect("Select provider to login:")
    t.keys("Down", "Enter")
    t.action("command", name="login", args="TEST_API_KEY")
    t.events({"type": "modal"})
    t.expect("enter to send")
    t.keys("/logout ", "Enter")
    t.expect("✓ logged in")
    t.keys("Enter")
    t.action("command", name="logout", args="chatgpt")
    t.keys("/manage-providers", "Enter")
    t.expect("Web search providers (priority order)")
    t.keys("Space", "Tab")
    t.send("\x1b[1;3B")
    t.wait(lambda: "disabled  Demo" in t.screen() and t.screen().find("Beta") < t.screen().find("Alpha"))
    t.save("providers")
    t.send("s")
    t.action(
        "command", name="manage-providers", disabled_by_name={"Demo": True}, search_provider_names=["Beta", "Alpha"]
    )
    t.keys("/sub-agent-model", "Enter")
    t.expect("Select sub-agent to configure:")
    t.keys("Down", "Enter")
    t.expect("Select model for Explorer:")
    t.keys("Down", "Right", "Tab", "Enter")
    t.action("command", name="sub-agent-model", args="local-mini:high:fast", target="Explorer", save_default=True)
    t.keys("/subagent ", "Enter")
    t.expect("Select sub-agent to configure:")
    t.keys("Enter", "Enter")
    t.action("command", name="sub-agent-model", args="__default__", target="__fast__", save_default=True)
    t.keys("C-d")
    t.verify_exit(alternate=False)
    assert t.screen().splitlines()[:2] == ["BEFORE-KLAUDE", "TEST-MODAL"]


def activity(t: Terminal) -> None:
    t.launch(
        "activity",
        repo_display="org/repo",
        branch="main",
        memory={"user": ["/opt/user.md"], "project": ["/opt/AGENTS.md"]},
        skills=[{"name": "local", "location": "user"}, {"name": "审查", "location": "project"}],
        skill_warnings={"project": ["example mismatch"]},
    )
    t.expect("user memory")
    t.expect("project memory")
    t.expect("project skills  1 · ctrl-o to expand")
    t.expect("1 skill warning · ctrl-o to expand")
    t.expect("org/repo [work] (main)")
    t.keys("C-o")
    t.expect("审查")
    t.expect("example mismatch")
    t.save("expanded")
    t.keys("C-o")
    t.status(
        busy=True,
        session_status={
            "owned": {"active_agents": 3, "active_shells": 1},
            "attention": [{"source_session_id": "b", "kind": "needs_input"}],
        },
        tasks=[
            {"status": "running", "agent_type": "general", "description": "Update files", "ref": {"session_id": "a"}},
            {
                "status": "running",
                "agent_type": "code_review",
                "description": "Inspect",
                "model_label": "Local",
                "effort": "low",
                "tool_count": 3,
                "ref": {"session_id": "b", "task_id": "B"},
                "activity": {
                    "last_tool": {"name": "Bash", "summary": "ls", "status": "success"},
                    "active_tools": [{"name": "Read", "summary": "notes.md"}],
                },
            },
            {"status": "running", "agent_type": "finder", "description": "Locate", "ref": {"session_id": "c"}},
        ],
    )
    t.events({"type": "ThinkingDeltaEvent", "data": {"content": "What next?"}})
    t.expect("1 background shell running")
    t.expect("CodeReview Inspect · Local low · 3 tools · Needs input")
    screen = t.save("main")
    assert screen.index("esc to interrupt") < screen.index("What next?") < screen.index("CodeReview")
    assert screen.index("Read  notes.md") < screen.index("General Update") < screen.index("3 agents running")
    t.tmux("resize-window", "-t", t.target, "-x", "45", "-y", "12")
    t.send("短输入")
    t.expect("❯ 短输入")
    assert "CodeReview" in t.save("narrow")
    t.keys("C-x")
    t.tmux("resize-window", "-t", t.target, "-x", "100", "-y", "30")
    t.status(busy=False, tasks=[], session_status={"execution": "waiting_agents"})
    t.expect("Waiting for agents")
    assert "Needs input" not in t.save("waiting")
    t.keys("C-d")
    t.verify_exit()


def tasks(t: Terminal) -> None:
    t.launch("tasks")
    t.send("/tasks")
    t.keys("Enter")
    t.expect("No background tasks")
    assert "Usage:" not in t.save("empty")
    t.keys("Escape")
    t.expect("enter to send")
    t.status(
        tasks=[
            {
                "ref": {"kind": "agent", "task_id": "a", "session_id": "child"},
                "status": "running",
                "description": "Explore",
                "output": "agent output",
            },
            {
                "ref": {"kind": "shell", "task_id": "s"},
                "status": "running",
                "description": "Build",
                "output": "shell output",
            },
        ]
    )
    t.expect("1 agent running · 1 background shell running")
    t.keys("/tasks ", "Enter")
    t.expect("agent output")
    t.action("command", name="tasks", args="output a 0 16384", panel=True, preview=True)
    t.events({"type": "task_output", "data": {"task_id": "a", "output": "first preview", "preview": True}})
    t.expect("first preview")
    t.action("command", name="tasks", args="output a 0 16384", panel=True, preview=True)
    t.events({"type": "task_output", "data": {"task_id": "a", "output": "second preview", "preview": True}})
    t.expect("second preview")
    t.save("preview")
    t.keys("Enter", "Down", "Enter")
    t.action("command", name="tasks", args="list", panel=True)
    t.events({"type": "task_notice", "data": {"task_id": "", "text": "Refreshed tasks."}})
    t.expect("Refreshed tasks.")
    t.keys("Down", "Down", "Enter", "collect tests", "Enter")
    t.expect("Send: collect tests?")
    t.keys("Enter")
    t.action("command", name="task-message", task_id="a", args="collect tests", panel=True)
    t.keys("Escape")
    t.action("command", name="tasks", args="output a 0 16384", panel=True, preview=True)
    t.keys("Right")
    t.action("command", name="tasks", args="output s 0 16384", panel=True, preview=True)
    t.events(
        {"type": "task_output", "data": {"task_id": "s", "output": "updated build", "preview": True}},
        {"type": "task_output", "data": {"task_id": "a", "output": "late agent answer", "preview": True}},
        {"type": "task_output", "data": {"task_id": "s", "error": "offline", "preview": True}},
    )
    t.expect("Refresh failed")
    t.expect("updated build")
    assert "late agent answer" not in t.save("stale")
    t.keys("Enter", "Enter")
    t.action("command", name="tasks", args="output s 0 4096", panel=True)
    t.events(
        {
            "type": "task_output",
            "data": {"task_id": "s", "text": "completed output", "truncated": True, "next_offset": 23},
        }
    )
    t.expect("completed output")
    t.save("output")
    t.keys("Right")
    t.action("command", name="tasks", args="output s 23 4096", panel=True)
    t.keys("Left")
    t.action("command", name="tasks", args="output s 0 4096", panel=True)
    t.keys("Enter", "Down", "Down", "Enter")
    t.expect("Stop this task?")
    t.keys("Enter")
    t.action("command", name="tasks", args="stop s", panel=True)
    t.keys("Escape")
    t.expect("shell output")
    t.keys("Escape")
    t.expect("enter to send")
    t.keys("C-d")
    t.expect("Exit Klaude?")
    t.keys("Escape")
    t.expect("enter to send")
    t.keys("C-d", "Enter")
    t.expect("enter to send")
    t.keys("C-d")
    t.expect("→ Keep working")
    t.keys("Down")
    t.expect("→ Stop tasks and exit")
    t.keys("Enter")
    t.verify_exit()


def boundaries(t: Terminal) -> None:
    t.launch("boundaries")
    t.events(
        {
            "type": "history",
            "data": [
                {"type": "UserMessageEvent", "raw_index": 0, "data": {"content": "first"}},
                {"type": "UserMessageEvent", "raw_index": 1, "data": {"content": "peer", "session_id": "other"}},
                {"type": "UserMessageEvent", "raw_index": 7, "data": {"content": "second"}},
                {"type": "AssistantTextDeltaEvent", "data": {"content": "Here is a block\n```sh\nprintf test\n```"}},
            ],
        }
    )
    t.keys("/copy code", "Enter")
    clipboard = t.home / "clipboard.txt"
    t.wait(lambda: clipboard.exists() and clipboard.read_text() == "printf test")
    t.expect("Copied last sh code block (11 chars)")
    t.keys("Escape", "Escape")
    t.expect("Select rewind point")
    t.save("rewind")
    t.keys("Enter")
    t.action("command", name="rewind", index=7, pivot_text="second")
    t.keys("/fork-session", "Enter")
    t.expect("Select fork point")
    t.keys("Enter")
    t.action("command", name="fork-session", index=-1)
    t.keys("C-d")
    t.verify_exit()


def startup(t: Terminal) -> None:
    t.launch("choose", "sessions")
    t.expect("already open")
    t.keys("Up", "Enter")
    t.expect("CHOSEN ok")
    t.verify_exit(alternate=False)
    t.launch("model", "models", "local")
    t.expect("Switch Model")
    t.keys("Down", "Right", "Tab", "Enter")
    t.expect("CHOSEN local-mini:high:fast")
    t.verify_exit(alternate=False)
    t.launch("filtered", "models", "mini")
    t.expect("CHOSEN local-mini")
    t.verify_exit(alternate=False)
    t.launch("terminate-picker", "models")
    t.expect("Switch Model")
    t.send_signal(signal.SIGTERM)
    t.expect("CHOSEN")
    t.verify_exit(alternate=False)


def signals(t: Terminal) -> None:
    for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
        t.launch(sig.name.lower())
        t.send("signal test")
        t.expect("❯ signal test")
        t.send_signal(sig)
        t.verify_exit()
        assert int((t.home / "received").read_text()) == sig
        draft = next((t.home / ".klaude/projects").glob("*/input/drafts/test-session.txt"))
        assert draft.read_text() == "signal test"


def replay(t: Terminal) -> None:
    t.launch("inline", alt_screen=False)
    t.events(
        {"type": "user", "text": "hello"},
        {"type": "thinking", "text": "private reasoning fixture"},
        {"type": "tool", "name": "Bash", "args": {"command": "pwd", "description": "check"}, "call_id": "b"},
        {"type": "tool_result", "call_id": "b", "status": "success", "text": "/work"},
        {"type": "ErrorEvent", "data": {"error_message": "Retrying", "can_retry": True}},
        {
            "type": "UserMessageEvent",
            "data": {"source": "peer_message", "peer_message": {"sender_label": "A", "body": "done"}},
        },
        {"type": "text", "text": "## Answer\n\n**Hello**"},
    )
    t.expect("Hello")
    compact = t.save("compact")
    assert "pwd ✓\n✘ Retrying\n  › A · Received" in compact
    assert "private reasoning fixture" not in compact
    t.events({"type": "AssistantMessage", "data": {"parts": [{"type": "text", "text": "## Answer\n\n**Hello**"}]}})
    t.keys("C-o")
    t.expect("private reasoning fixture")
    assert t.save("expanded").count("Hello") == 1
    t.keys("C-d")
    t.verify_exit(alternate=False)


def notifications(t: Terminal) -> None:
    t.launch("notifications")
    log = t.home / "notifications.tty"
    t.tmux("pipe-pane", "-O", "-t", t.target, f"cat > {shlex.quote(str(log))}")

    def contains(text: str) -> bool:
        return log.is_file() and text.encode() in log.read_bytes()

    prefix = "\x1b]777;notify;klaude;"
    t.events(
        {"type": "history", "data": [{"type": "TaskFinishEvent", "data": {"task_result": "Old answer"}}]},
        {"type": "SessionTitleChangedEvent", "data": {"title": "测试"}},
        {"type": "TaskStartEvent"},
    )
    t.wait(lambda: contains("\x1b]0;◐ 测试 | work\x07"))
    t.wait(lambda: contains("\x1b]0;◓ 测试 | work\x07"))
    t.events(
        {"type": "TaskFinishEvent", "data": {"session_id": "child", "task_result": "Child"}},
        {"type": "TaskFinishEvent", "data": {"task_result": "Task cancelled"}},
        {"type": "TaskStartEvent"},
        {"type": "TaskFinishEvent", "data": {"task_result": "测试\n \x1b]52;c;INERT\x07 finished"}},
    )
    t.wait(lambda: contains("\x1b]0;✅ 测试 | work\x07"))
    t.wait(lambda: contains(f"{prefix}测试 finished\x1b\\"))
    t.events({"type": "LocateSessionEvent"})
    t.wait(lambda: contains("\x1b]0;● HERE 测试 | work\x07"))
    t.wait(lambda: contains("\x1b]0;○ HERE 测试 | work\x07"))
    t.wait(lambda: log.read_bytes().count("\x1b]0;✅ 测试 | work\x07".encode()) == 2)
    trace = log.read_bytes()
    assert prefix.encode() + b"Session open in this terminal\x1b\\" in trace
    assert trace.count(prefix.encode()) == 2 and b"INERT" not in trace
    t.keys("C-d")
    t.verify_exit()


def rewind(t: Terminal) -> None:
    t.launch("rewind")
    activity = t.home / "activity"
    t.send("\x1b[?997;2n\x1b]7501;states=working,done\x1b\\")
    t.send("original draft")
    t.expect("❯ original draft")
    t.wait(lambda: activity.is_file())
    before = int(activity.read_text())
    t.send("\x1b[<64;1;5M")
    t.wait(lambda: int(activity.read_text()) > before)
    before = int(activity.read_text())
    t.events(
        {"type": "status", "data": {"session_id": "fork"}},
        {"type": "prefill", "text": "新输入"},
        {
            "type": "history",
            "data": [
                {
                    "type": "ForkSummaryEntry",
                    "data": {
                        "summary": "**New plan**",
                        "source_message_count": 2,
                        "tokens_before": 1200,
                        "cache_hit_rate": 0.65,
                    },
                }
            ],
        },
    )
    t.expect("❯ 新输入")
    t.expect("Rewind Summary")
    t.expect("Summarized 2 messages · ~1.2k tokens")
    t.expect("cache hit 65%")
    assert "New plan" in t.save("summary") and before == int(activity.read_text())
    t.status(session_id="test-session")
    t.expect("❯ original draft")
    t.status(session_id="fork")
    t.expect("❯ 新输入")
    t.keys("C-x", "C-d")
    t.verify_exit()


def debug_session(t: Terminal) -> None:
    home = t.stage / "debug"
    profile = home / ".klaude"
    profile.mkdir(parents=True)
    for name in ("klaude-config.yaml", "klaude-auth.json"):
        shutil.copyfile(t.stage / "config" / ".klaude" / name, profile / name)
    t.launch("debug", "--debug", home=home)
    t.expect("Klaude Code")
    log = t.home / "debug.tty"
    t.tmux("pipe-pane", "-O", "-t", t.target, f"cat > {shlex.quote(str(log))}")
    t.tmux("resize-window", "-t", t.target, "-x", "96", "-y", "28")
    t.wait(lambda: log.is_file() and b"\x1b[1;38;2;144;144;204mKlaude Code" in log.read_bytes())
    assert "\x1b[38;2;144;144;204m▌".encode() in log.read_bytes()
    t.send("/tasks")
    t.keys("Enter")
    t.expect("No background tasks")
    assert "Usage:" not in t.save("empty")
    t.keys("Escape")
    t.expect("enter to send")
    t.send("/tasks list")
    t.keys("Enter")
    t.expect("No background tasks.")
    assert "untrusted data" not in t.save("list")
    t.keys("C-d")
    debug = profile / "logs/debug.log"
    t.verify_exit(banner=f"Debug log: {debug.resolve()}")
    trace = debug.read_text()
    assert "terminal.start" in trace and "terminal.stop" in trace and "fixture-not-a-real-key" not in trace


@contextmanager
def local_model(home: Path) -> Iterator[Model]:
    sys.path.insert(0, str(ROOT))
    try:
        from tests.blood.process.fixture import CONFIG, Model
    finally:
        sys.path.pop(0)

    profile = home / ".klaude"
    profile.mkdir(parents=True)
    with Model() as model:
        (profile / "klaude-config.yaml").write_text(CONFIG.format(port=model.server_port))
        thread = threading.Thread(target=model.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        try:
            yield model
            assert not model.errors, model.errors
        finally:
            for step in model.script:
                step.release.set()
            model.shutdown()
            thread.join()


def controlling_terminal(t: Terminal) -> None:
    home = t.stage / "controlling-terminal"
    with local_model(home):
        t.launch("controlling-terminal", home=home, app="rex", tty_stdin=True)
        t.keys("draft", "C-g")
        t.expect("❯ draft via editor")
        t.send("\x1b[99;9u")
        t.peer()
        t.send_signal(signal.SIGTERM)
        t.verify_exit()
        [draft] = home.glob(".klaude/projects/*/input/drafts/*.txt")
        assert draft.read_text() == "draft via editor"


def image_inputs(t: Terminal) -> None:
    home = t.stage / "image-inputs"
    with local_model(home) as model:
        t.launch("image-inputs", home=home)
        [session] = home.glob(".klaude/projects/*/sessions/*")
        source = home / "work" / "sample.png"
        images = [sample_png(8, 8), sample_png(9, 8)]
        for i, prompt in enumerate(("看图 ", "/grill-me 方案 ")):
            # Replacing the source must not change the previous turn's image.
            source.write_bytes(images[i])
            reply = f"image received {i}"
            step = model.add(reply)
            t.send(prompt)
            t.paste(str(source))
            t.expect(f"❯ {prompt}[image: sample.png]")
            t.keys("Enter")
            users = json.loads(step.wait())
            if i == 1:
                assert "Topic to grill me about:\n方案 [image sample.png]" in users[-1][0]["text"]
            received = [
                base64.b64decode(part["image_url"]["url"].split(",", 1)[1])
                for content in users
                for part in content
                if part["type"] == "image_url"
            ]
            assert received == images[: i + 1], received
            t.expect(reply)
            t.expect("enter to send")
        t.keys("C-d")
        t.verify_exit(session=session.name)
        events = [json.loads(line) for line in (session / "events.jsonl").read_text().splitlines()]
        messages = [event["data"] for event in events if event["type"] == "UserMessage"]
        for message, image in zip(messages, images, strict=True):
            [part] = [item for item in message["parts"] if item["type"] == "image_file"]
            snapshot = Path(part["file_path"])
            assert part["frozen"] and snapshot.parent == session / "images"
            assert snapshot.read_bytes() == image


def interrupted(t: Terminal, *, alternate: bool) -> None:
    name = "esc-alt" if alternate else "esc-inline"
    home = t.stage / name
    profile = home / ".klaude"

    def messages() -> list[dict[str, Any]]:
        files = list(profile.glob("projects/*/sessions/*/events.jsonl"))
        return [json.loads(line) for line in files[0].read_text().splitlines()] if files else []

    def retractions() -> list[dict[str, Any]]:
        return [item["data"] for item in messages() if item["type"] == "RetractEntry"]

    def submit(text: str) -> None:
        t.send(text)
        t.keys("Enter")

    def prompt() -> str:
        lines = t.screen().splitlines()
        return lines[max(i for i, line in enumerate(lines) if line.startswith("────")) - 1].strip()

    with local_model(home) as model:
        args = [] if alternate else ["--no-alt-screen"]
        t.launch(name, *args, home=home)
        t.expect("enter to send")
        before = "1:1:1" if alternate else "0:0:0"
        assert t.flags() == before
        first = model.add("discarded A", hold=True)
        submit("before-output 还没回答")
        assert "before-output" in first.wait()
        submit("/model local")
        t.expect("This command cannot be queued")
        submit("/status")
        t.expect("Session status")
        submit("/context")
        t.expect("System tools ·")
        t.save("busy-commands")
        t.keys("Escape")
        t.expect("enter to send")
        t.wait(lambda: len(retractions()) == 1)
        first.release.set()
        marker = retractions()[0]
        assert marker["retracted_text"] == "before-output 还没回答"
        assert messages()[marker["retracted_line"]]["type"] == "UserMessage"
        assert prompt() == "❯ before-output 还没回答"
        assert t.save("prefilled").count("before-output 还没回答") == 1
        t.keys("C-x")
        second = model.add("discarded B", hold=True)
        submit("with-draft")
        assert "before-output" not in second.wait()
        t.send("新草稿")
        t.expect("❯ 新草稿")
        t.keys("Escape")
        t.expect("enter to send")
        second.release.set()
        assert prompt() == "❯ 新草稿"
        assert "with-draft" in t.save("draft") and len(retractions()) == 1
        t.keys("C-x")
        third = model.add("discarded C", hold=True)
        queued = model.add("continued after interrupt")
        submit("queue-first")
        assert "queue-first" in third.wait()
        submit("queue-second")
        t.expect("Next step: 1")
        t.keys("Escape")
        assert "queue-second" in queued.wait()
        third.release.set()
        t.expect("continued after interrupt")
        t.expect("enter to send")
        assert "Next step: 1" not in t.save("resumed") and len(retractions()) == 1
        last = model.add("discarded D", hold=True, prefix="visible answer")
        submit("after-output")
        assert "after-output" in last.wait()
        t.expect("visible answer")
        t.keys("Escape")
        t.expect("enter to send")
        last.release.set()
        screen = t.save("visible")
        assert "after-output" in screen and "visible answer" in screen
        assert "after-output" not in prompt() and len(retractions()) == 1
        assert "discarded" not in screen and not model.errors
        first_part = model.add("split reply", hold=True)
        next_part = model.add("literal received")
        t.paste("split start\n--- split ---\n!printf literal-follow-up")
        t.send("\x1b\r")
        assert "split start" in first_part.wait()
        t.expect("Task end: 1")
        first_part.release.set()
        assert "!printf literal-follow-up" in next_part.wait()
        t.expect("literal received")
        t.expect("enter to send")
        assert "This command cannot be queued" not in t.save("continued").split("split start")[-1]
        t.keys("C-d")
        session = next(profile.glob("projects/*/sessions/*/events.jsonl")).parent.name
        t.verify_exit(alternate=alternate, session=session)
        if alternate:
            data = disconnect_run(t, home, hangup=True, session=session)
            assert b"Session ID:" not in data and b"Resume with:" not in data
            (home / "disconnected.ansi").write_bytes(data)


def background_session(t: Terminal, *, agent: bool) -> None:
    name = "bg-agent" if agent else "bg-shell"
    home = t.stage / name
    with local_model(home) as model:
        child = report = None
        if agent:
            model.add("Agent", type="finder", description="child work", prompt="child-task")
            child = model.add(
                "Bash",
                child=True,
                hold=True,
                prefix="**child-live**",
                command="printf child-trace",
                description="child tool",
            )
            report = model.add("child report", child=True, hold=True)
        else:
            model.add(
                "Bash",
                command=r"printf '甲乙abc\n'; while test ! -f finish; do sleep .05; done; printf 'done\n'",
                description="held shell",
                run_in_background=True,
                timeout_ms=15000,
            )
        parent = model.add("parent finished")
        follow = model.add("report acknowledged")
        t.launch(name, home=home)
        [session] = (home / ".klaude").glob("projects/*/sessions/*")
        t.send("exercise task")
        t.keys("Enter")
        if child:
            child.wait()
        parent.wait()
        t.expect("parent finished")
        if agent:
            t.expect("Waiting for agents")
            t.expect("1 agent running  /tasks")
            t.expect("Launch  Finder child work · in background")
        else:
            t.expect("1 background shell running  /tasks")
        t.save("waiting")
        t.send("/tasks")
        t.keys("Enter")
        t.expect("child work · running" if agent else "甲乙abc")
        t.save("browse")
        t.keys("Escape")
        t.expect("enter to send")
        if child and report:
            assert "child-live" not in t.screen()
            t.tmux("resize-window", "-t", t.target, "-y", "80")
            t.keys("C-o")
            t.expect("▌ ● child-live")
            live = t.save("streaming")
            assert "child-task" not in live and live.count("child-live") == 1
            child.release.set()
            report.wait()
            t.expect("printf child-trace")
            tools = t.save("live-tools")
            assert tools.count("child-live") == 1 and tools.count("printf child-trace") == 1
            assert "child-task" not in tools and "in 240 · out 48" in tools
            t.keys("C-o")
            t.wait(lambda: "child-live" not in t.screen())
            report.release.set()
        else:
            (home / "work" / "finish").touch()
            t.expect("› Shell   held shell  completed · exit 0")
            t.send("check previous result")
            t.expect("❯ check previous result")
            t.keys("Enter")
        follow.wait()
        t.expect("report acknowledged")
        t.expect("enter to send")
        result = "▌ Finder child work ✓" if agent else "› Shell   held shell  completed · exit 0"
        screen = t.save("completed")
        assert screen.count(result) == 1 and "source=background_task" not in screen, screen
        if agent:
            assert screen.count("child report") == 1 and "1 agent running" not in screen
            assert "child-live" not in screen and "child-trace" not in screen
            assert screen.count("+ 2 available skills") == 1
            t.keys("C-o")
            t.expect("↳ finder")
            detail = t.save("completed-detail")
            assert detail.count("↳ finder") == detail.count("printf child-trace") == 1
            assert "in 360 · out 72" in detail
            t.keys("C-o")
            t.expect(result)
        else:
            assert "Background shell held shell" not in screen
        t.keys("C-d")
        t.verify_exit(session=session.name)
        logs = (home / ".klaude").glob("projects/*/sessions/*/events.jsonl")
        before = {path: path.read_bytes() for path in logs}
        assert len(before) == (2 if agent else 1)
        t.launch(name + "-restore", "-r", session.name[:4], home=home)
        t.expect("report acknowledged")
        replay = t.save("replayed")
        assert replay.count(result) == 1 and "source=background_task" not in replay, replay
        if agent:
            assert "child-trace" not in replay and "child-task" not in replay and "↳ finder" not in replay
            assert replay.count("Launch  Finder child work") == 1 and replay.count("child report") == 1
            t.tmux("resize-window", "-t", t.target, "-y", "80")
            t.keys("C-o")
            t.expect("printf child-trace")
            expanded = t.save("expanded")
            assert "child-task" not in expanded and "source=background_task" not in expanded, expanded
            assert expanded.count("↳ finder") == 1 and expanded.count("printf child-trace") == 1
            assert "in 360 · out 72" in expanded
            t.keys("C-o")
            t.expect(result)
            assert "child-trace" not in t.screen()
        t.keys("C-d")
        t.verify_exit(session=session.name)
        assert {path: path.read_bytes() for path in before} == before


def child_file_changes(t: Terminal) -> None:
    home = t.stage / "child-edits"
    path = home / "work" / "child-doc.md"
    with local_model(home) as model:
        model.add("Agent", type="general-purpose", model="child", description="write notes", prompt="child-task")
        step = model.add("Write", child=True, hold=True, file_path=str(path), content="# Child-title\nNotes\n")
        model.add("**Child** finished\n\n- [Notes](file:///stub)", child=True)
        model.add("waiting for notes")
        follow = model.add("received notes")
        t.launch("child-edits", home=home)
        [session] = (home / ".klaude").glob("projects/*/sessions/*")
        t.tmux("resize-window", "-t", t.target, "-y", "70")
        t.keys("write markdown", "Enter")
        step.wait()
        t.expect("waiting for notes")
        step.release.set()
        follow.wait()
        t.expect("received notes")
        t.expect("enter to send")
        assert path.read_text() == "# Child-title\nNotes\n"
        compact = t.save("compact")
        assert compact.count("▌ ↳ Child finished") == 1 and "▌   Notes" in compact
        assert compact.count("± 1 file  +2") == 1 and compact.count("./child-doc.md  +2") == 1
        assert "Child-title" not in compact and "288 tokens" in compact
        t.keys("C-t")
        t.expect("Child-title")
        diffs = t.save("diffs")
        assert "1 tool · 288 tokens" in diffs and diffs.count("Child-title") == 1
        assert diffs.index("▌ ↳ Child finished") < diffs.index("./child-doc.md  +2") < diffs.index("Child-title")
        t.keys("C-t")
        t.wait(lambda: "Child-title" not in t.screen())
        t.keys("C-d")
        t.verify_exit(session=session.name)

        t.launch("child-edits-restore", "-r", session.name, home=home)
        t.tmux("resize-window", "-t", t.target, "-y", "70")
        t.expect("received notes")
        assert "Child-title" not in t.screen()
        t.keys("C-t")
        t.expect("Child-title")
        replay = t.save("diffs-replayed")
        assert replay.count("Child-title") == 1 and "1 tool · 288 tokens" in replay
        assert replay.index("./child-doc.md  +2") < replay.index("Child-title")
        t.keys("C-d")
        t.verify_exit(session=session.name)


def parallel_agents(t: Terminal) -> None:
    home = t.stage / "parallel-agents"
    with local_model(home) as model:
        launch = model.add("Agent", type="finder", description="first", prompt="first-task")
        second = {"type": "finder", "description": "second", "prompt": "second-task"}
        launch.delta["tool_calls"].append(
            {
                "index": 1,
                "id": "call-second",
                "type": "function",
                "function": {"name": "Agent", "arguments": json.dumps(second)},
            }
        )
        children = [model.add(f" finish-{tag}", prefix=f"**live-{tag}**", child=True, hold=True) for tag in ("A", "B")]
        model.add("parent waiting")
        wake = model.add("both received")
        t.launch("parallel-agents", home=home)
        [session] = (home / ".klaude").glob("projects/*/sessions/*")
        t.tmux("resize-window", "-t", t.target, "-y", "80")
        t.keys("parallel", "Enter")
        for child in children:
            child.wait()
        t.expect("2 agents running  /tasks")
        t.expect("parent waiting")
        t.keys("C-o")
        t.expect("▌ ● live-A")
        t.expect("▌ ● live-B")
        streaming = t.save("parallel")
        assert streaming.count("▌ ● live-") == 2 and "first-task" not in streaming and "second-task" not in streaming
        children[1].release.set()
        children[0].release.set()
        reports = wake.wait()
        assert reports.count("finish-A") == reports.count("finish-B") == 1
        t.expect("both received")
        t.expect("enter to send")
        expanded = t.save("expanded")
        assert expanded.count("↳ finder") == 2 and "in 360 · out 72" in expanded
        t.keys("C-o")
        t.expect("▌ Finder first ✓")
        compact = t.save("completed")
        assert compact.count("▌ Finder second ✓") == compact.count("▌ Finder first ✓") == 1
        assert compact.count("finish-A") == compact.count("finish-B") == 1
        assert "↳ finder" not in compact and "source=background_task" not in compact
        t.keys("C-d")
        t.verify_exit(session=session.name)


def unused_sessions(t: Terminal) -> None:
    home = t.stage / "clean"
    profile = home / ".klaude"
    profile.mkdir(parents=True)
    for name in ("klaude-config.yaml", "klaude-auth.json"):
        shutil.copyfile(t.stage / "config" / ".klaude" / name, profile / name)

    def active() -> Path:
        [meta] = profile.glob("projects/*/sessions/*/meta.json")
        return meta.parent

    t.launch("clean", home=home)
    empty = active()
    t.keys("C-d")
    t.verify_exit()
    assert not empty.exists() and (home / "test-trash" / empty.name / "meta.json").is_file()
    t.launch("clean-inline", "--no-alt-screen", home=home)
    t.expect("enter to send")
    assert t.flags() == "0:0:0"
    inline = active()
    t.keys("C-d")
    t.verify_exit(alternate=False)
    assert not inline.exists() and (home / "test-trash" / inline.name / "meta.json").is_file()
    t.launch("preserve", home=home)
    kept = active()
    draft = kept.parents[1] / "input" / "drafts" / f"{kept.name}.txt"
    draft.parent.mkdir(exist_ok=True, parents=True)
    draft.write_text("未提交的草稿")
    t.keys("C-d")
    t.verify_exit()
    assert kept.is_dir() and draft.read_text() == "未提交的草稿"
    t.launch("resume-draft", "-r", kept.name, home=home)
    t.expect("❯ 未提交的草稿")
    t.save("recovered")
    t.keys("C-x", "C-d")
    t.verify_exit()
    assert kept.is_dir() and not draft.exists()
    assert sorted(path.name for path in (home / "test-trash").iterdir()) == sorted([empty.name, inline.name])


def local_commands(t: Terminal) -> None:
    home = t.stage / "shell"
    profile = home / ".klaude"
    profile.mkdir(parents=True)
    for name in ("klaude-config.yaml", "klaude-auth.json"):
        shutil.copyfile(t.stage / "config" / ".klaude" / name, profile / name)
    (home / ".bash_profile").write_text("alias tui_alias='printf alias-%s'\n")
    t.launch("shell", home=home)

    def submit(text: str) -> None:
        t.send(text)
        t.keys("Enter")

    def messages() -> list[dict[str, Any]]:
        files = list(profile.glob("projects/*/sessions/*/events.jsonl"))
        if not files:
            return []
        return [json.loads(line) for line in files[0].read_text().splitlines()]

    submit("！tui_alias \"$TERM_PROGRAM\"; printf '\\n'; printf '<中文 & xyz>\\n' >&2; exit 2")
    t.expect("            alias-tmux")
    t.expect("            <中文 & xyz>")
    t.expect("            Command exited with code 2")
    t.wait(lambda: len(messages()) == 1)
    saved = messages()[0]
    assert saved["type"] == "UserMessage" and saved["data"]["source"] == "bash_mode"
    text = saved["data"]["parts"][0]["text"]
    assert "<bash-input>tui_alias" in text and "<bash-stdout>Command exited with code 2\n" in text
    assert "&lt;中文 &amp; xyz&gt;" in text
    assert t.save("nonzero").count("Command exited with code 2") == 1
    submit("!true")
    t.wait(lambda: len(messages()) == 2)
    empty = messages()[-1]["data"]["parts"][0]["text"]
    warning = ""
    if sys.platform == "linux" and "<bash-stdout>(no output)</bash-stdout>" not in empty:
        # Linux bash -ilc can report the lack of a controlling terminal.
        warning = (
            "bash: cannot set terminal process group (-1): Inappropriate ioctl for device\n"
            "bash: no job control in this shell\n"
        )
    assert f"<bash-stdout>{warning or '(no output)'}</bash-stdout>" in empty, empty
    t.expect("            " + ("bash: no job control in this shell" if warning else "(no output)"))
    submit(r"""!printf 'stage-%s\n' first; sleep 1; printf 'stage-%s\n' second""")
    t.expect("            stage-first")
    assert "stage-second" not in t.save("running")
    submit("!touch SHOULD_NOT_EXECUTE")
    t.expect("cannot be queued")
    t.expect("            stage-second")
    t.expect("enter to send")
    assert not (home / "work" / "SHOULD_NOT_EXECUTE").exists()
    submit("""!echo $$ > "$HOME/group"; sh -c 'echo $$ > "$HOME/child"; exec sleep 8'; touch continued""")
    t.wait(lambda: (home / "child").exists() and (home / "child").read_text().strip().isdigit())
    pids = [int((home / path).read_text()) for path in ("group", "child")]
    t.keys("Escape")
    t.expect("Command cancelled")
    t.wait(lambda: len(messages()) == 4)
    assert "<bash-stdout>(command cancelled)</bash-stdout>" in messages()[-1]["data"]["parts"][0]["text"]
    assert all(item["type"] == "UserMessage" for item in messages())
    t.wait(lambda: subprocess.run(["ps", "-p", ",".join(map(str, pids))], capture_output=True).returncode != 0)
    assert not (home / "work" / "continued").exists()
    t.save("cancelled")
    t.keys("C-d")
    t.verify_exit()
    session = next(profile.glob("projects/*/sessions/*/events.jsonl")).parent.name
    t.launch("shell-restored", "-r", session, home=home)
    t.expect("            Command exited with code 2")
    t.expect("            <中文 & xyz>")
    t.expect("            Command cancelled")
    assert "local-command-caveat" not in t.save("history")
    assert len(messages()) == 4
    submit("!seq 1 2200")
    t.wait(lambda: len(messages()) == 5)
    value = messages()[-1]["data"]["parts"][0]["text"]
    assert f"&lt;...{200 + len(warning.splitlines())} lines omitted...&gt;" in value
    assert "\n1\n2\n" in value and "\n2199\n2200" in value
    output = next(profile.glob("projects/*/sessions/*/tool_outputs/*log"))
    assert output.read_text().splitlines() == warning.splitlines() + [str(i) for i in range(1, 2201)]
    submit("""!awk 'BEGIN {for (i=0;i<120000;i++) print "1234567890"}'""")
    t.wait(lambda: len(messages()) == 6)
    value = messages()[-1]["data"]["parts"][0]["text"]
    assert "Output truncated due to length. Full output saved to:" in value
    saved_output = Path(value.split("saved to: ", 1)[1].split("</bash-stdout>")[0])
    assert saved_output.parent == output.parent
    assert saved_output.read_text() == warning + "1234567890\n" * 120000
    submit(
        r"!printf '\033['; sleep .15; printf '31m\344'; sleep .15; printf '\270\255\033[0m\033]0;INVISIBLE'; "
        r"sleep .15; printf 'REST\033'; sleep .15; printf '\\文\n'"
    )
    t.wait(lambda: len(messages()) == 7)
    assert f"<bash-stdout>{warning}中文\n</bash-stdout>" in messages()[-1]["data"]["parts"][0]["text"]
    t.expect("            中文")
    t.keys("C-d")
    t.verify_exit()


def auth_rejection(t: Terminal) -> None:
    home = t.stage / "auth-rejection"
    with local_model(home) as model:
        config = home / ".klaude" / "klaude-config.yaml"
        with config.open("a") as stream:
            stream.write("""  - provider_name: isolated
    protocol: bedrock
    aws_profile: missing-credentials
    aws_region: us-east-1
    model_list:
      - model_id: locked-model
        model_label: Locked Model
""")
        t.launch("auth-rejection", home=home)
        [session] = home.glob(".klaude/projects/*/sessions/*")
        t.keys("/model locked-model", "Enter", "Enter")
        label = "Locked Model via isolated"
        t.expect(label)
        t.keys("test missing profile", "Enter")
        t.expect("credentials are missing")
        t.expect("enter to send")
        assert label in t.save("failed-auth")
        t.keys("/model local", "Enter", "Enter")
        t.expect("local via fixture")
        model.add("successful recovery")
        t.keys("retry on local", "Enter")
        t.expect("successful recovery")
        t.expect("enter to send")
        t.keys("C-d")
        t.verify_exit(session=session.name)


def preferences(t: Terminal) -> None:
    home = t.stage / "config"
    profile = home / ".klaude"
    profile.mkdir(parents=True)
    config = profile / "klaude-config.yaml"
    config.write_text("""main_model: local-fake
fast_model: local-fake
compact_model: local-fake
provider_list:
- provider_name: localhost
  protocol: responses
  api_key: '${LOCAL_KEY}'
  base_url: http://127.0.0.1:1/v1
  model_list:
  - model_name: local-fake
    model_id: local-fake-1
    model_label: Local Test
    supported_efforts: [low, medium, high]
    thinking: {reasoning_effort: medium}
  - model_name: local-mini
    model_id: local-mini-1
    model_label: Local Mini
    supported_efforts: [low, medium, high]
    thinking: {reasoning_effort: medium}
    speeds: {fast: {service_tier: priority}}
web_search:
  providers:
  - provider: exa
  - provider: openai
    model: local-mini
    api_key: '${LOCAL_KEY}'
""")
    auth = profile / "klaude-auth.json"
    auth.write_text(json.dumps({"env": {"LOCAL_KEY": "fixture-not-a-real-key"}}))
    t.launch("config", home=home)
    t.expect("localhost")
    t.keys("/model local-mini:high:fast", "Enter")
    t.expect("/ local-mini")
    t.expect("Local Mini · high · fast")
    assert "Local Test ·" not in t.save("model-one")
    t.keys("Escape")
    t.expect("Local Test ·")
    t.keys("Escape")
    t.expect("Local Test medium via localhost")
    assert "main_model: local-fake" in config.read_text()
    t.keys("/model not-a-model", "Enter")
    t.expect("No matches")
    t.keys("Escape")
    t.expect("Local Mini ·")
    t.keys("Escape")
    t.expect("Local Test medium via localhost")
    t.keys("BTab")
    t.expect("high")
    t.keys("C-l")
    t.expect("Switch Model")
    t.keys("Down", "Right", "Tab", "C-s")
    t.expect("Saved default:")
    t.save("saved")
    assert "local-mini:high:fast@localhost" in config.read_text()
    t.keys("/sub-agent-model", "Enter")
    t.expect("Select sub-agent to configure:")
    t.keys("finder", "Enter")
    t.expect("Select model for finder:")
    t.keys("local-mini", "Enter")
    t.expect("finder model:")
    assert "finder:" in config.read_text()
    t.keys("/manage-providers", "Enter")
    t.expect("Web search providers")
    t.keys("Tab", "j", "s")
    t.expect("Provider settings saved")
    saved = config.read_text()
    assert "fixture-not-a-real-key" not in saved and "${LOCAL_KEY}" in saved
    assert saved.index("provider: openai") < saved.index("provider: exa") and "model: local-mini" in saved
    t.keys("/config", "Enter")
    t.expect("Configuration reloaded.")
    assert "theme: dark" in config.read_text()
    t.keys("/login ", "Enter")
    t.expect("Select provider to login:")
    t.keys("EXA_API_KEY", "Enter")
    t.expect("Enter EXA_API_KEY")
    t.peer()
    t.keys("fake-for-menu-test", "Enter")
    t.expect("login flow completed")
    assert "fake-for-menu-test" not in t.screen()
    assert json.loads(auth.read_text())["env"]["EXA_API_KEY"] == "fake-for-menu-test"
    t.keys("/logout ", "Enter")
    t.expect("Select provider to logout:")
    t.keys("Enter")
    t.expect("Are you sure")
    t.peer()
    t.keys("y", "Enter")
    t.expect("logout flow completed")
    assert "EXA_API_KEY" not in json.loads(auth.read_text())["env"]
    t.save("auth-return")
    t.keys("C-d")
    t.verify_exit(alternate=False)
    assert "BEFORE-KLAUDE" in t.screen() and "fake-for-menu-test" not in t.screen()


def foreground_commands(t: Terminal) -> None:
    home = t.stage / "modal-active"
    with local_model(home) as model:
        model.add("Agent", type="finder", description="held task", prompt="child-task")
        child = model.add("background result", child=True, hold=True)
        model.add("parent finished")
        follow = model.add("unwanted answer", hold=True)
        t.launch("modal-active", home=home)
        [session] = home.glob(".klaude/projects/*/sessions/*")
        t.keys("run the agent", "Enter")
        child.wait()
        t.expect("parent finished")
        t.expect("1 agent running  /tasks")
        t.expect("enter to send")
        (home / "hold-config").touch()
        t.keys("/config", "Enter")
        t.wait(lambda: (home / "editor.pid").exists() and t.flags() == "0:0:0")
        t.peer()
        child.release.set()
        follow.wait()
        interrupted = t.peer("interrupt", session.name)
        assert interrupted["status"]["control"]["paused"]
        assert "background result" not in t.save("paused")
        follow.release.set()
        (home / "editor.release").touch()
        t.expect("Configuration reloaded.")
        t.expect("background result")
        t.expect("enter to send")
        assert t.flags() == "1:1:1"
        assert "unwanted answer" not in t.save("resumed")
        assert "theme: dark" in (home / ".klaude/klaude-config.yaml").read_text()
        t.keys("C-d")
        t.verify_exit(alternate=False, session=session.name)

    home = t.stage / "modal-stop"
    with local_model(home):
        (home / "hold-config").touch()
        t.launch("modal-stop", home=home)
        t.keys("/config invalid", "Enter")
        t.expect("config failed (exit code: 2)")
        (home / "fail-editor").touch()
        t.keys("/config", "Enter")
        t.expect("config failed (exit code: 1)")
        (home / "fail-editor").replace(home / "failure-checked")
        t.keys("/config", "Enter")
        pid = home / "editor.pid"
        t.wait(lambda: pid.exists() and pid.read_text().strip().isdigit())
        first = pid.read_text().strip()
        t.keys("C-c")
        t.expect("(cancelled)")
        assert t.flags() == "1:1:1"
        t.peer()
        t.keys("/config", "Enter")
        t.wait(lambda: (current := pid.read_text().strip()).isdigit() and current != first)
        t.send_signal(signal.SIGTERM)
        t.verify_exit(alternate=False)
        assert subprocess.run(["ps", "-p", pid.read_text().strip()], capture_output=True).returncode != 0

    home = t.stage / "modal-auth"
    with local_model(home):
        t.launch("modal-auth", "--no-alt-screen", home=home)
        t.expect("enter to send")
        t.keys("/login exa", "Enter")
        t.expect("Enter EXA_API_KEY")
        parent = (home / "driver.pid").read_text().strip()
        [pid_text] = subprocess.check_output(["pgrep", "-P", parent], text=True).split()
        t.send("unsaved-credential")
        t.peer()
        command = subprocess.check_output(["ps", "-ww", "-p", pid_text, "-o", "args="], text=True)
        assert command.strip().endswith(" login EXA_API_KEY")
        assert "unsaved-credential" not in command and "unsaved-credential" not in t.save("hidden")
        t.send_signal(signal.SIGTERM)
        t.verify_exit(alternate=False)
        assert subprocess.run(["ps", "-p", pid_text], capture_output=True).returncode != 0
        assert "unsaved-credential" not in t.screen()
        assert not (home / ".klaude/klaude-auth.json").exists()


def editor_during_turn(t: Terminal) -> None:
    home = t.stage / "editor-active"
    with local_model(home) as model:
        step = model.add("finished inside editor", hold=True)
        t.launch("editor-active", home=home)
        t.keys("session in progress", "Enter")
        assert "session in progress" in step.wait()
        t.keys("wait-editor", "C-g")
        t.wait(lambda: (home / "editor.pid").is_file() and t.flags() == "0:0:0")
        log = next(home.glob(".klaude/projects/*/sessions/*/events.jsonl"))
        step.release.set()
        t.wait(lambda: "TaskMetadataItem" in log.read_text())
        assert "finished inside editor" in log.read_text()
        assert "finished inside editor" not in t.save("paused")
        (home / "editor.release").touch()
        t.expect("finished inside editor")
        t.expect("❯ wait-editor via editor")
        assert t.flags() == "1:1:1"
        t.save("resumed")
        t.keys("C-_")
        t.wait(lambda: "❯ wait-editor via editor" not in t.screen())
        t.expect("❯ wait-editor")
        t.keys("C-x", "C-d")
        t.verify_exit(session=log.parent.name)
        assert not list(home.glob(".klaude/tmp/input-*.md"))


def side_questions(t: Terminal) -> None:
    home = t.stage / "side-questions"
    with local_model(home) as model:
        turn = model.add("primary answer", hold=True)
        side = model.add("side **answer**", hold=True)
        t.launch("side-questions", home=home)
        t.keys("main work", "Enter")
        assert "main work" in turn.wait()
        t.keys("/btw what about 中文?", "Enter")
        assert "what about 中文?" in side.wait()
        t.expect("Side question: what about 中文?")
        assert "esc to interrupt" in t.save("pending")
        side.release.set()
        t.expect("cache hit 0%")
        done = t.save("answered")
        assert "side answer" in done and "what about 中文?" in done
        assert "Side question:" not in done and "Answering side question…" not in done
        assert "esc to interrupt" in done
        turn.release.set()
        t.expect("primary answer")
        t.expect("enter to send")
        t.keys("/recap", "Enter")
        t.expect("※ Recap")
        log = next(home.glob(".klaude/projects/*/sessions/*/events.jsonl"))
        t.keys("C-d")
        t.verify_exit(session=log.parent.name)
        t.launch("side-restored", "-r", log.parent.name, home=home)
        t.expect("※ Recap")
        history = t.save("history")
        assert history.count("side answer") == history.count("what about 中文?") == 1
        t.keys("C-d")
        t.verify_exit(session=log.parent.name)


def interrupt_editor(t: Terminal) -> None:
    t.launch("editor-sigterm")
    t.keys("wait-editor", "C-g")
    pid = t.home / "editor.pid"
    t.wait(lambda: pid.exists() and pid.read_text().strip().isdigit())
    assert t.flags() == "0:0:0"
    t.send_signal(signal.SIGTERM)
    t.verify_exit()
    assert subprocess.run(["ps", "-p", pid.read_text().strip()], capture_output=True).returncode != 0
    assert not list(t.home.glob(".klaude/tmp/input-*.md"))
    draft = next(t.home.glob(".klaude/projects/*/input/drafts/*.txt"))
    assert draft.read_text() == "wait-editor"


def main() -> None:
    stage = Path(tempfile.mkdtemp(prefix="klaude-tui-pty-", dir="/tmp")).resolve()
    print(f"PTY evidence in {stage}", flush=True)
    (stage / "bin").mkdir()
    (stage / "assets").symlink_to(ROOT / "src/klaude_code", target_is_directory=True)
    tmux = shutil.which("tmux")
    assert tmux is not None
    (stage / "bin" / "tmux").symlink_to(tmux)
    helper(
        stage,
        "trash",
        """case "$1" in
  "$HOME"/.klaude/projects/*/sessions/*) ;;
  *) exit 2 ;;
esac
mkdir -p "$HOME/test-trash"
mv "$1" "$HOME/test-trash/"
""",
    )
    helper(stage, "pbcopy", 'cat > "$HOME/clipboard.txt"')
    helper(stage, "pngpaste", 'printf clipboard-image > "$1"')
    helper(
        stage,
        "editor",
        r"""test -z "${OSC7577_TOKEN:-}"
hold_editor() {
    echo $$ > "$HOME/editor.pid"
    while [ ! -f "$HOME/editor.release" ]; do sleep 0.03; done
}
case "$1" in
*.yaml)
    if [ -f "$HOME/fail-editor" ]; then exit 23; fi
    if [ -f "$HOME/hold-config" ]; then hold_editor; fi
    echo "theme: dark" >> "$1" ;;
*)
    if grep -q wait-editor "$1"; then
        stty raw -echo
        hold_editor
    fi
    printf " via editor\n" >> "$1"
    ;;
esac""",
    )
    helper(
        stage,
        "run",
        """home=$1
tools=$2
app=$3
shift 3
cd "$home/work"
stty -g > "$home/before.stty"
echo BEFORE-KLAUDE
# The non-interactive wrapper shares the editor's foreground group. Catch
# Ctrl-C here so dash keeps checking the terminal after the child exits.
trap ':' INT
ssh_tty=""
mux=""
if [ "$app" = "ssh-test" ]; then ssh_tty="test"; mux="$TMUX"; fi
env -i SSH_TTY="$ssh_tty" TMUX="$mux" HOME="$home" KLAUDE_ASSETS="$tools/../assets" PATH="$tools:/usr/bin:/bin" EDITOR="$tools/editor" \\
    LANG=en_US.UTF-8 SHELL=/bin/bash TERM=tmux-256color TERM_PROGRAM="$app" OSC7577_TOKEN=fixture-only-abcdefghijklmnop /bin/sh -c 'echo $$ > "$HOME/driver.pid"; exec "$@"' _ "$@"
stty -g > "$home/after.stty"
echo AFTER-KLAUDE
cmp "$home/before.stty" "$home/after.stty" && echo TERMIOS-RESTORED
read -r done""",
    )
    t = Terminal(stage, build(stage))
    try:
        if binary := os.environ.get("TUI_CLI"):
            controlling_terminal(Terminal(stage, Path(binary).resolve()))
            preferences(Terminal(stage, Path(binary).resolve()))
            auth_rejection(Terminal(stage, Path(binary).resolve()))
            foreground_commands(Terminal(stage, Path(binary).resolve()))
            editor_during_turn(Terminal(stage, Path(binary).resolve()))
            image_inputs(Terminal(stage, Path(binary).resolve()))
            side_questions(Terminal(stage, Path(binary).resolve()))
            debug_session(Terminal(stage, Path(binary).resolve()))
            unused_sessions(Terminal(stage, Path(binary).resolve()))
            local_commands(Terminal(stage, Path(binary).resolve()))
            for alternate in (True, False):
                interrupted(Terminal(stage, Path(binary).resolve()), alternate=alternate)
            child_file_changes(Terminal(stage, Path(binary).resolve()))
            parallel_agents(Terminal(stage, Path(binary).resolve()))
            for agent in (True, False):
                background_session(Terminal(stage, Path(binary).resolve()), agent=agent)
        disconnected(t)
        scroll(t)
        scroll(t, rex=True)
        model_scroll(t)
        graphics(t)
        editor(t)
        interrupt_editor(t)
        attachments(t)
        paste_draft(t)
        path_index(t)
        remote_clipboard(t)
        interactions(t)
        replay(t)
        rewind(t)
        notifications(t)
        startup(t)
        menus(t)
        tasks(t)
        activity(t)
        boundaries(t)
        signals(t)
    finally:
        t.tmux("kill-server", check=False)


if __name__ == "__main__":
    main()
