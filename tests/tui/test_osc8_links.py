import io
import re
from pathlib import Path

import pytest
from rich.console import Console, RenderableType
from rich.text import Text

from klaude_code.protocol import events, message
from klaude_code.protocol.models import TaskFileChange
from klaude_code.tui import workspace
from klaude_code.tui.components.rich.theme import ThemeKey, get_theme
from klaude_code.tui.components.task_file_changes import render_task_file_change_summary
from klaude_code.tui.components.tools._common import render_path


@pytest.fixture(autouse=True)
def terminal_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")


def _print(renderable: RenderableType, *, tty: bool) -> tuple[str, str]:
    output = io.StringIO()
    console = Console(
        file=output,
        width=100,
        force_terminal=tty,
        color_system="truecolor" if tty else None,
        record=True,
        theme=get_theme().app_theme,
    )
    console.print(renderable, end="")
    return output.getvalue(), console.export_text(styles=False)


@pytest.mark.parametrize("path_kind", ["absolute", "relative", "home"])
def test_file_links_use_resolved_uri_and_preserve_display_width(
    path_kind: str, tmp_path: Path, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    monkeypatch.setattr(workspace, "_active_work_dir", work_dir)
    monkeypatch.delenv("KLAUDE_HYPERLINKS", raising=False)
    name = "报告 #1?.md"
    expected = f"./{name}"
    target = work_dir / name
    if path_kind == "absolute":
        path = str(target)
    elif path_kind == "home":
        path = expected = f"~/{name}"
        target = isolated_home / name
    else:
        path = name

    text = render_path(path, ThemeKey.TOOL_PARAM_FILE_PATH)
    ansi, exported = _print(text, tty=True)
    redirected, _ = _print(text, tty=False)
    without_link, _ = _print(Text(expected, style=ThemeKey.TOOL_PARAM_FILE_PATH), tty=True)

    assert "\033]8;id=" in ansi
    assert f";{target.resolve().as_uri()}\033\\" in ansi
    assert "\033]8;;\033\\" in ansi
    assert re.sub(r"\033\]8;[^\033]*\033\\", "", ansi) == without_link
    assert text.cell_len == Text(expected).cell_len
    assert exported == redirected == text.plain == expected


@pytest.mark.parametrize("setting", ["0", "OFF", " false "])
def test_file_link_opt_out_keeps_directory_display(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, setting: str
) -> None:
    monkeypatch.setattr(workspace, "_active_work_dir", tmp_path)
    monkeypatch.setenv("KLAUDE_HYPERLINKS", setting)

    text = render_path("docs/", ThemeKey.METADATA, is_directory=True)
    ansi, exported = _print(text, tty=True)

    assert "\033]8;" not in ansi
    assert exported == "./docs/"


def test_invalid_target_stays_plain_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KLAUDE_HYPERLINKS", raising=False)
    text = render_path("file\0name", ThemeKey.METADATA)

    ansi, _ = _print(text, tty=True)

    assert "\033]8;" not in ansi


def test_task_file_summary_inherits_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(workspace, "_active_work_dir", tmp_path)
    monkeypatch.delenv("KLAUDE_HYPERLINKS", raising=False)
    event = events.TaskFileChangeSummaryEvent(
        session_id="session",
        summary=message.TaskFileChangeSummaryEntry(files=[TaskFileChange(path="src/app.py", added=1, created=True)]),
    )

    ansi, exported = _print(render_task_file_change_summary(event), tty=True)

    assert f";{(tmp_path / 'src/app.py').resolve().as_uri()}\033\\" in ansi
    assert "+ ./src/app.py  +1" in exported
