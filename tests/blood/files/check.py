"""Compare the native file tools to the Python reference in a disposable workspace.

Run with uv run --no-sync --offline python tests/blood/files/check.py.
"""

from __future__ import annotations

import asyncio
import base64
import difflib
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path
from random import Random
from typing import Any

ROOT = Path(__file__).resolve().parents[3]
type Data = dict[str, Any]
type Call = tuple[str, Data | str]
FIELDS = {"role", "status", "output_text", "parts", "ui_extra", "side_effects"}
GRAY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR4nGNgYAAAAAMAAbitOmMAAAAASUVORK5CYII="
)


def build(stage: Path) -> Path:
    binary = stage / "probe"
    subprocess.run(
        [ROOT / "scripts/blood-module", "--driver", Path(__file__).with_name("driver.blood"), binary, "files"],
        check=True,
        timeout=180,
    )
    return binary


def native(binary: Path, work: Path, calls: list[Call], **state: Any) -> Data:
    payload = {"work_dir": str(work), "calls": [{"name": name, "args": args} for name, args in calls], **state}
    proc = subprocess.run(
        [binary],
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        check=True,
        timeout=60,
        umask=0o022,
    )
    return json.loads(proc.stdout)


async def reference(work: Path, calls: list[Call], **state: Any) -> Data:
    from klaude_code.protocol.models import FileChangeSummary, FileStatus
    from klaude_code.protocol.models.file_tracking import build_file_changes_since
    from klaude_code.tool.core.context import TodoContext, ToolContext
    from klaude_code.tool.file.apply_patch_tool import ApplyPatchTool
    from klaude_code.tool.file.edit_tool import EditTool
    from klaude_code.tool.file.read_tool import ReadTool
    from klaude_code.tool.file.write_tool import WriteTool

    tools = {"Read": ReadTool, "Write": WriteTool, "Edit": EditTool, "apply_patch": ApplyPatchTool}
    tracker = {path: FileStatus.model_validate(status) for path, status in state.get("tracker", {}).items()}
    summary = FileChangeSummary.model_validate(state.get("summary", {}))
    before = summary.model_copy(deep=True)
    ctx = ToolContext(
        file_tracker=tracker,
        todo_context=TodoContext(lambda: [], lambda _: None),
        session_id="compat",
        work_dir=work,
        file_change_summary=summary,
    )
    results = []
    for name, args in calls:
        result = await tools[name].call(args if isinstance(args, str) else json.dumps(args), ctx)
        results.append(result.model_dump(mode="json", include=FIELDS))
    return {
        "results": results,
        "summary": summary.model_dump(mode="json"),
        "tracker": {path: status.model_dump(mode="json") for path, status in tracker.items()},
        "changes": [change.model_dump(mode="json") for change in build_file_changes_since(before, summary)],
    }


def compare(label: str, expected: Any, actual: Any) -> None:
    if expected == actual:
        return

    def lines(obj: Any) -> list[str]:
        return json.dumps(obj, indent=2, sort_keys=True, ensure_ascii=False).splitlines(keepends=True)

    diff = difflib.unified_diff(lines(expected), lines(actual), "python", "blood", n=1)
    raise AssertionError(f"{label}\n" + "".join(line[:500] for line in diff)[:4000])


def disk(work: Path) -> dict[str, bytes | int | None]:
    return {
        str(p.relative_to(work)): None
        if p.is_dir()
        else p.read_bytes()
        if p.stat().st_size < 8 << 20
        else p.stat().st_size
        for p in work.rglob("*")
    }


def read(path: str, **kwargs: Any) -> Call:
    return "Read", {"file_path": path, **kwargs}


def write(path: str, text: str) -> Call:
    return "Write", {"file_path": path, "content": text}


def edit(path: str, search: str, replacement: str, **kwargs: Any) -> Call:
    return "Edit", {"file_path": path, "old_string": search, "new_string": replacement, **kwargs}


def patch(body: str, *, raw: bool = False) -> Call:
    text = f"*** Begin Patch\n{body}\n*** End Patch"
    return "apply_patch", text if raw else {"patch": text}


def fixtures(work: Path) -> None:
    from PIL import Image

    work.mkdir()
    (work / "dir").mkdir()
    for name in ("__init__.py", "other.py", "dir_notes.txt", "dir.py", "schema.ts", "Z.txt"):
        (work / "dir" / name).touch()
    (work / "protected").mkdir()
    (work / "protected/source").write_text("keep\n")
    (work / "protected").chmod(0o555)
    (work / "tool.py").write_bytes(b"def foo(value):\n    return value\n\nprint(foo(42))\n")
    (work / "tool.py").chmod(0o775)
    (work / "readonly").write_text("keep\n")
    (work / "readonly").chmod(0o444)
    (work / "empty").touch()
    (work / "binary").write_bytes(b"\x00a\x02b")
    (work / "lossy").write_bytes(b"bad\xffbytes\n")
    (work / "broken-utf16").write_bytes(b"\xff\xfe\x41\x00\x00\xd8\x01")
    (work / "plain").write_text("first\nsecond\nthird\nlast")
    (work / "link").symlink_to("plain")
    (work / "outside").symlink_to(work.parent)
    (work / "quote").write_text("“hello”\nhello — there  \nend\n")
    (work / "curly’s.txt").write_text("typographic")
    (work / "one.md").write_text("1  \n2  \n3\n")
    (work / "repeat").write_text("x\nx\nx\n")
    (work / "orig").write_bytes(b"\xef\xbb\xbfhello\r\nworld\r\n")
    (work / "utf16").write_bytes("工作😀\r\nsecond\r\n".encode("utf-16"))
    (work / "long").write_text("长" * 65535 + "🐍\r\nlast\n")
    (work / "many").write_text("hello\n" * 3001)
    (work / "bounded").write_text(("🙂" * 1200 + "\n") * 90)
    (work / "note.ipynb").write_text(
        json.dumps(
            {
                "cells": [
                    {"cell_type": "markdown", "source": ["Title", "\n"]},
                    {
                        "cell_type": "code",
                        "source": "func()",
                        "outputs": [{"text": ["one"]}, {"data": {"text/plain": "2"}}],
                    },
                ]
            }
        )
    )
    (work / "invalid.png").write_bytes(b"<html>not an image</html>")
    (work / "tiny.jpg").write_bytes(GRAY_PNG)
    for kind, filename in (("PNG", "photo.jpg"), ("JPEG", "tiny.jpeg"), ("GIF", "tiny.gif"), ("WEBP", "tiny.webp")):
        data = io.BytesIO()
        Image.new("RGB", (10, 8), (57, 96, 123)).save(data, kind)
        (work / filename).write_bytes(data.getvalue())
    Image.new("RGB", (8001, 32), (57, 96, 123)).save(work / "wide.png")
    with (work / "huge").open("wb") as stream:
        stream.truncate((1 << 30) + 1)
    with (work / "huge.png").open("wb") as stream:
        stream.truncate((64 << 20) + 1)


def batches(work: Path) -> list[list[Call]]:
    return [
        [
            read("empty"),
            read("empty"),
            read("plain"),
            read("link"),
            read("plain", limit=0),
            read("plain", offset=2, limit="2"),
            read("plain", offset=200),
            read("plain", offset=-2, limit=-4),
            read("binary"),
            read("lossy"),
            read("dir"),
            read("dir/no/existing"),
            read("missing"),
            read("curly's.txt"),
            read("orig"),
            read("utf16"),
            read("long"),
            read("many"),
            read("bounded"),
            read("/dev/zero"),
            read("/dev/null"),
            read(str(work / "plain")),
            read("note.ipynb"),
            read("invalid.png"),
            read("huge.png"),
            read("photo.jpg"),
            read("tiny.jpeg"),
            read("tiny.gif"),
            read("tiny.webp"),
            read("wide.png"),
            read("tiny.jpg"),
            read("dir.py"),
            read("missing/../plain"),
            read("plain/../orig"),
            read("plain/missing"),
            read("@plain"),
            read("broken-utf16"),
            read("plain", offset="1_0"),
            read("plain", limit="1.00"),
            read("plain", limit="bad", offset=2.6),
            ("Read", {"offset": "bad", "limit": []}),
        ],
        [
            ("Read", {}),
            ("Write", {"file_path": False}),
            ("Edit", {}),
            ("apply_patch", {}),
            ("Edit", {"file_path": 5, "replace_all": "wrong"}),
            edit("plain", "first", "before", replace_all=0.0),
            edit("dir", "", ""),
            edit("new", "a", "b"),
            write("dir", "x"),
            write("plain/leaf", "x"),
            write("plain/dir/leaf", "x"),
            write("huge", "x"),
            edit("huge", "x", "y"),
            write("unseen", "new\n"),
            write("unseen", "hello\n"),
            write("docs/setup.md", "Hi  \r\nthere\r\n"),
            read("docs/setup.md"),
            edit("docs/setup.md", "Hi  ", "Hello  "),
            edit("docs/setup.md", "there", ""),
            write("raw", "one\r\ntwo\r\n"),
            edit("raw", "two", "three"),
            read("raw"),
            write("one.md", "too early"),
            edit("quote", "end", "start"),
            read("quote"),
            edit("quote", '"hello"', '"world"'),
            edit("quote", "hello - there", "next"),
            read("repeat"),
            edit("repeat", "x", "y"),
            edit("repeat", "x", "y", replace_all="yes"),
            read("tool.py"),
            edit("tool.py", "def foo(wrong_arg):", "pass"),
            edit("tool.py", "42", "42"),
            edit("tool.py", "foo", "bar", replace_all=True),
            read("tool.py"),
            read("tool.py"),
            edit("orig", "hello", "HELLO"),
            edit("utf16", "工作😀", "完成😄"),
        ],
        [
            patch(
                "*** Add File: init.md\n+# Note\n+\n+Hello\n*** Update File: orig\n*** Move to: folder/result\n-HELLO\n+new\n world\n*** Delete File: repeat",
                raw=True,
            ),
            patch(
                "*** Update File: plain\n-first\n+ONE\n*** Add File: ok\n+a\n*** Update File: plain\n-wrong\n+bad\n*** Update File: missing\n-x\n+y"
            ),
            patch("*** Update File: plain\n-first\n+x\n*** Update File: plain\n-x\n+top"),
            patch("*** Update File: plain\n@@ second\n-third\n+THREE\n last\n*** End of File"),
            patch("*** Update File: absent\n-1\n+2"),
            patch("*** Add File: before\n+saved\n*** Add File: dir\n+fail\n*** Add File: skipped\n+no"),
            patch("*** Update File: outside/x\n-old\n+new"),
            patch("*** Update File: ../x\n-old\n+new"),
            patch("*** Add File: ../escape\n+bad"),
            patch("*** Add File: plain/subdir/leaf\n+bad"),
            patch("*** Update File: dir\n-1\n+2"),
            patch("*** Delete File: one.md"),
            patch("*** Add File: empty2\n+"),
            patch("*** Update File: empty2\n+one"),
            patch("*** Update File: utf16\n*** Move to: moved\n-完成😄\n+done\n*** Update File: moved\n-done\n+new"),
            patch("*** Update File: moved\n*** Move to: next\n-done\n+x"),
            patch("*** Update File: moved\n*** Move to: next\n-new\n+x\n*** Add File: next\n+after move"),
            patch("*** Add File: \n*** Add File: other\n+ok"),
            patch("*** Update File: plain\n-top\n+x\n@@ \n-second\n+y"),
            patch("*** Update File: plain\n*** End of File\n-invalid"),
            patch("*** Update File: lossy\n+x\n*** Update File: broken-utf16\n+y"),
            ("apply_patch", {"patch": "not a patch"}),
        ],
        *(
            [
                [
                    read("readonly"),
                    write("readonly", "wrong\n"),
                    edit("readonly", "keep", "wrong"),
                    patch("*** Update File: readonly\n-keep\n+wrong"),
                    patch(
                        "*** Update File: protected/source\n*** Move to: new-target\n-keep\n+moved\n*** Add File: not-saved\n+never"
                    ),
                    patch("*** Update File: protected/source\n*** Move to: new-target\n-keep\n+moved twice"),
                ]
            ]
            if os.geteuid() != 0
            else []
        ),
    ]


def verify_snapshot(result: Data) -> None:
    from PIL import Image

    for part in result["parts"]:
        path = Path(part["file_path"])
        assert path == Path(result["ui_extra"]["file_path"])
        payload = path.read_bytes()
        assert len(payload) == part["byte_size"] and len(payload) <= 3_932_160
        assert hashlib.sha256(payload).hexdigest() == part["sha256"] == path.stem
        assert part["frozen"] and path.parent.name == "images" and path.parent.parent.name == "compat"
        if result["output_text"].startswith("[image] tiny.jpg "):
            assert payload == GRAY_PNG and part["mime_type"] == "image/png"
            continue
        with Image.open(path) as image:
            assert image.get_format_mimetype() == part["mime_type"]
            assert max(image.size) <= 8000
            pixel = image.convert("RGB").getpixel((0, 0))
            assert isinstance(pixel, tuple) and all(
                abs(c - target) <= 5 for c, target in zip(pixel, (57, 96, 123), strict=True)
            )
            # Independent native and Pillow encoders need not generate identical bitstreams.
            part["file_path"] = result["ui_extra"]["file_path"] = str(path.with_stem(f"{image.width}x{image.height}"))
            del part["sha256"], part["byte_size"]


def inspect_results(calls: list[Call], actual: Data) -> list[Data]:
    from klaude_code.protocol.message import ToolResultMessage

    results: list[Data] = []
    for (name, _), result in zip(calls, actual["results"], strict=True):
        assert result["tool_name"] == name
        model = ToolResultMessage.model_validate(result)
        data = model.model_dump(mode="json", include=FIELDS)
        verify_snapshot(data)
        results.append(data)
    return results


def inspect_tracker(tracker: Data) -> Data:
    from klaude_code.protocol.models import FileStatus

    statuses = {}
    for path, status in tracker.items():
        value = FileStatus.model_validate(status)
        if Path(path).is_file():
            stat = Path(path).stat()
            assert value.matches_stat(stat), path
            assert value.mtime == stat.st_mtime, path
        statuses[path] = value.model_dump(mode="json", exclude={"mtime", "mtime_ns", "ctime_ns"})
    return statuses


async def check_restored(binary: Path, work: Path) -> None:
    path = work / "restored"
    path.write_text("alpha\none\n")
    state = await reference(work, [read(path.name)])
    original = path.stat()
    tracker = state["tracker"]
    tracker[str(path)].update(is_memory=True, is_skill=True, skill_attachment_source="explicit")
    repeat = native(binary, work, [read(path.name)], tracker=tracker)
    assert repeat["results"][0]["output_text"].startswith("File unchanged")
    path.write_text("alpha\ntwo\n")
    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    assert path.stat().st_size == original.st_size and path.stat().st_mtime_ns == original.st_mtime_ns
    calls = [edit(path.name, "alpha", "beta"), write(path.name, "stale"), read(path.name), read(path.name)]
    expected = await reference(work, calls, tracker=tracker)
    actual = native(binary, work, calls, tracker=tracker)
    compare("same-size external modification", expected["results"], inspect_results(calls, actual))
    assert all("modified externally" in result["output_text"] for result in actual["results"][:2])
    assert "two" in actual["results"][2]["output_text"] and path.read_text() == "alpha\ntwo\n"
    compare("tracker after retry", inspect_tracker(expected["tracker"]), inspect_tracker(actual["tracker"]))
    retry = await reference(work, [read(path.name)], tracker=actual["tracker"])
    assert retry["results"][0]["output_text"].startswith("File unchanged")

    legacy = {str(path): {"mtime": path.stat().st_mtime}}
    edit_call = [edit(path.name, "two", "three")]
    restored = native(binary, work, edit_call, tracker=legacy)
    assert restored["results"][0]["status"] == "success" and path.read_text() == "alpha\nthree\n"
    stale = native(binary, work, [write(path.name, "stale")], tracker={str(path): {"mtime": 1.25}})
    assert "modified externally" in stale["results"][0]["output_text"]
    assert path.read_text() == "alpha\nthree\n"
    print("PASS Python/Blood tracker restoration, same-stat external changes and mtime-only history")


async def check_snapshot_failures(binary: Path, stage: Path) -> None:
    from klaude_code.const import ProjectPaths

    for cause in ("blocked", "readonly"):
        if cause == "readonly" and os.geteuid() == 0:
            continue
        work = stage / cause
        work.mkdir()
        (work / "image.png").write_bytes(GRAY_PNG)
        images = ProjectPaths.for_work_dir(work).images_dir("compat")
        if cause == "blocked":
            images.parent.parent.mkdir(parents=True)
            images.parent.write_text("blocked")
        else:
            images.mkdir(parents=True)
            images.chmod(0o555)
        calls = [read("image.png")]
        try:
            expected = await reference(work, calls)
            actual = native(binary, work, calls)
            compare(cause, expected["results"], inspect_results(calls, actual))
            assert actual["results"][0]["status"] == "error" and not actual["tracker"]
            assert not images.is_dir() or not list(images.iterdir())
        finally:
            if cause == "readonly":
                images.chmod(0o755)
    print("PASS image snapshot failures leave no pending files, attachments or tracker entries")


def check_move_aliases(binary: Path, work: Path) -> None:
    # The reference can delete the destination when the two names alias one directory entry.
    for name, target in (("move", "move"), ("case", "CASE"), ("café", "cafe\u0301"), ("link-a", "link-b")):
        source, destination = work / name, work / target
        source.write_text("initial\n")
        alias = destination.exists()
        if name == "link-a":
            destination.hardlink_to(source)
        calls = [read(name), patch(f"*** Update File: {name}\n*** Move to: {target}\n-initial\n+kept")]
        result = native(binary, work, calls)
        assert result["results"][1]["status"] == "success"
        assert destination.read_text() == "kept\n" and source.exists() == alias
        assert list(result["tracker"]) == [str(destination)]
        inspect_tracker(result["tracker"])
    print("PASS same-path, case, Unicode and hard link moves preserve the destination")


async def check_large(binary: Path, work: Path) -> None:
    path = work / "large.txt"
    row = ("a" * 1018 + "🙂\r\n").encode()
    assert len(row) == 1024
    with path.open("wb") as stream:
        for _ in range(32):
            stream.write(row * 1024)
        stream.write(b"tail")
    calls = [read(path.name, limit=2), read(path.name, offset=32768, limit=2), read(path.name, offset=32770)]
    expected = await reference(work, calls)
    actual = native(binary, work, calls)
    compare("large file pages", expected["results"], inspect_results(calls, actual))
    compare("large file digest", inspect_tracker(expected["tracker"]), inspect_tracker(actual["tracker"]))
    assert not actual["tracker"][str(path)]["read_complete"]
    assert "tail" in actual["results"][1]["output_text"]
    print("PASS 32 MiB CRLF/UTF-8 file, first page, final page, past EOF and normalized SHA-256")


def check_offload(binary: Path, work: Path) -> None:
    from klaude_code.tool.core.offload import offload_tool_output

    log = work / "existing.log"
    cases = [
        ("Read", "a\n" * 20001),
        ("Bash", "中🙂" * 20000),
        ("Bash", "中🙂" * 20000 + "!"),
        ("Bash", "x\r\n" * 2000),
        ("Bash", "x\r\ny\u2028" * 1000 + "last\v"),
        ("Task", "α" * 20000 + "\n" * 20001),
    ]
    for name, text in cases:
        log.write_bytes(text.encode())
        expected = offload_tool_output(text, name, existing_output_path=log, offload_dir=work)
        actual = native(binary, work, [], offload={"name": name, "text": text, "existing": str(log)})
        compare(f"offload {name} ({len(text)})", asdict(expected), actual)
        assert log.read_bytes() == text.encode()
    text = "line\r\n" * 2001
    actual = native(binary, work, [], offload={"name": "Test/Output", "text": text, "existing": "missing"})
    path = Path(actual["offloaded_path"])
    assert path.is_relative_to(Path.home()) and path.parent.name == "tool_outputs"
    assert path.parent.parent.name == "compat" and path.name.startswith("klaude-test_output-")
    assert path.read_bytes() == text.encode()
    expected = offload_tool_output(text, "Test/Output", existing_output_path=path, offload_dir=work)
    compare("offload saved output", asdict(expected), actual)
    print("PASS offload character and line boundaries, Read exemption, reused and newly saved logs")


def check_diffs(binary: Path, work: Path) -> None:
    from klaude_code.tool.file.diff_builder import build_structured_diff

    random = Random(2356)

    def sample(alphabet: str | list[str]) -> str:
        return "".join(random.choices(alphabet, k=random.randint(1, 12)))

    pairs = [(sample("abcXYZ123"), sample("abcXYZ123")) for _ in range(500)]
    pairs.extend(("\n".join(sample("abcde")), "\n".join(sample("abcde"))) for _ in range(300))
    source = (ROOT / "src/klaude_code/tool/file/read_handlers.py").read_text().splitlines()
    for _ in range(200):
        start = random.randrange(len(source) - 25)
        lines = source[start : start + 25]
        updated = lines.copy()
        for _ in range(random.randint(1, 4)):
            i = random.randrange(len(updated))
            if random.choice([True, False]):
                updated[i] = updated[i].replace("context", "tool_context").replace("file", "path") + " # change"
            else:
                updated[i] = random.choice(source)
        pairs.append(("\n".join(lines), "\n".join(updated)))
    words = ["one ", "two ", "three ", "four ", "five "]
    pairs.extend((sample(words), sample(words)) for _ in range(140))

    # A single persisted tracker lets each second Write diff against its paired baseline.
    calls = [write("scratch", text) for pair in pairs for text in pair]
    results = native(binary, work, calls)["results"][1::2]
    for (old, new), actual in zip(pairs, results, strict=True):
        expected = build_structured_diff(old, new, file_path=str(work / "scratch"))
        compare(f"{old[:80]!r} -> {new[:80]!r}", expected.model_dump(mode="json"), actual["ui_extra"])
    print(f"PASS {len(pairs)} exact diffs, including line statistics, unified hunks and character spans")


async def check(stage: Path, binary: Path) -> None:
    work = stage / "work"
    calls = batches(work)
    fixtures(work)
    expected: list[tuple[Data, dict[str, bytes | int | None]]] = []
    state: Data = {}
    for group in calls:
        outcome = await reference(work, group, **state)
        for result in outcome["results"]:
            verify_snapshot(result)
        state = {k: outcome[k] for k in ("tracker", "summary")}
        expected.append(({**outcome, "tracker": inspect_tracker(outcome["tracker"])}, disk(work)))
    work.rename(stage / "expected")
    Path.home().rename(stage / "reference-home")
    Path.home().mkdir()
    fixtures(work)
    state = {}
    failures: list[str] = []
    for group, (ref, files) in zip(calls, expected, strict=True):
        result = native(binary, work, group, **state)
        state = {k: result[k] for k in ("tracker", "summary")}
        result["results"] = inspect_results(group, result)
        result["tracker"] = inspect_tracker(result["tracker"])
        for args, left, right in zip(group, ref["results"], result["results"], strict=True):
            try:
                compare(str(args)[:120], left, right)
            except AssertionError as err:
                failures.append(str(err))
        for key in ("summary", "tracker", "changes"):
            try:
                compare(key, ref[key], result[key])
            except AssertionError as err:
                failures.append(str(err))
        actual_files = disk(work)
        if actual_files != files:
            failures.append(
                f"disk mismatch: {[p for p in files.keys() | actual_files.keys() if files.get(p) != actual_files.get(p)]}"
            )
    if failures:
        raise AssertionError("\n\n".join(failures))
    for directory in [stage / "expected", work]:
        assert (directory / "tool.py").stat().st_mode & 0o777 == 0o775
        assert (directory / "readonly").read_text() == "keep\n"
    print(f"PASS {sum(map(len, calls))} tool calls, payloads, trackers, summaries, task changes and on-disk files")
    await check_restored(binary, work)
    await check_snapshot_failures(binary, stage)
    check_move_aliases(binary, work)
    await check_large(binary, work)
    check_offload(binary, work)
    check_diffs(binary, work)


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="klaude-file-check-", dir="/tmp") as tmp:
        stage = Path(tmp).resolve()
        binary = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else build(stage)
        home = stage / "home"
        home.mkdir()
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "TMPDIR": str(stage)}
        os.environ.clear()
        os.environ.update(env)
        os.chdir(stage)
        asyncio.run(check(stage, binary))


if __name__ == "__main__":
    main()
