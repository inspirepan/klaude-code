from __future__ import annotations

import base64
import io
import os
from pathlib import Path

import pytest

from klaude_code.tui.terminal import image as terminal_image
from klaude_code.tui.terminal import supports_kitty_graphics

# Captured before the autouse fixture stubs the module attribute.
_REAL_FILE_TRANSMISSION_DETECTION = terminal_image._supports_kitty_file_transmission  # pyright: ignore[reportPrivateUsage]


@pytest.fixture(autouse=True)
def _force_kitty_support(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    """Ensure existing tests run as if Kitty graphics is supported."""
    monkeypatch.setattr(terminal_image, "supports_kitty_graphics", lambda: True)
    # Exercise the inline transmission path by default; the file-based medium
    # (dependent on the host TERM/SSH env) has dedicated tests below.
    monkeypatch.setattr(terminal_image, "_supports_kitty_file_transmission", lambda: False)


def _png_bytes(width: int = 18, height: int = 18) -> bytes:
    return (
        b"\x89PNG\r\n\x1a\n"
        b"\x00\x00\x00\rIHDR"
        + width.to_bytes(4, "big")
        + height.to_bytes(4, "big")
        + b"\x08\x02\x00\x00\x00"
        + b"\x00\x00\x00\x00"
    )


def test_print_kitty_image_skips_svg_without_png_bytes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    svg_path = tmp_path / "render-mermaid-arch.svg"
    svg_path.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')

    def _convert_to_png(path: Path) -> bytes | None:
        raise AssertionError("conversion should not be called for svg files")

    def _write_kitty_graphics(out: io.StringIO, encoded_data: str, *, size_param: str) -> None:
        raise AssertionError("svg files should not be rendered via kitty graphics")

    output = io.StringIO()
    monkeypatch.setattr(terminal_image, "_convert_to_png", _convert_to_png)
    monkeypatch.setattr(terminal_image, "_write_kitty_graphics", _write_kitty_graphics)

    terminal_image.print_kitty_image(svg_path, file=output)

    assert output.getvalue().strip() == f"[[Image: {svg_path}]]"


def test_print_kitty_image_skips_conversion_for_png_bytes_with_svg_suffix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    fake_svg = tmp_path / "flow.svg"
    fake_svg.write_bytes(_png_bytes())

    write_calls: list[str] = []

    def _write_kitty_graphics(out: io.StringIO, encoded_data: str, *, size_param: str) -> None:
        write_calls.append(size_param)

    def _convert_to_png(path: Path) -> bytes | None:
        raise AssertionError("conversion should not be called for png bytes")

    monkeypatch.setattr(terminal_image, "_write_kitty_graphics", _write_kitty_graphics)
    monkeypatch.setattr(terminal_image, "_convert_to_png", _convert_to_png)

    terminal_image.print_kitty_image(fake_svg, file=io.StringIO())

    assert write_calls == ["c=2,r=1,C=1"]


def _rendered_size_params(
    monkeypatch: pytest.MonkeyPatch,
    png_path: Path,
    *,
    terminal_cols: int,
) -> list[str]:
    size_params: list[str] = []

    def _write_kitty_graphics(out: io.StringIO, encoded_data: str, *, size_param: str) -> None:
        size_params.append(size_param)

    monkeypatch.setattr(terminal_image, "_write_kitty_graphics", _write_kitty_graphics)
    monkeypatch.setattr(terminal_image.shutil, "get_terminal_size", lambda: os.terminal_size((terminal_cols, 24)))

    terminal_image.print_kitty_image(png_path, file=io.StringIO())
    return size_params


def test_print_kitty_image_expands_rows_for_tall_image_readability(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    png_path = tmp_path / "tall.png"
    png_path.write_bytes(_png_bytes(width=303, height=1219))

    assert _rendered_size_params(monkeypatch, png_path, terminal_cols=80) == ["c=50,r=101,C=1"]


@pytest.mark.parametrize("terminal_cols,expected_size", [(80, "c=80,r=89,C=1"), (120, "c=100,r=112,C=1")])
def test_print_kitty_image_uses_full_width_budget_for_portrait(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, terminal_cols: int, expected_size: str
) -> None:
    png_path = tmp_path / "screenshot.png"
    png_path.write_bytes(_png_bytes(width=1080, height=2400))

    assert _rendered_size_params(monkeypatch, png_path, terminal_cols=terminal_cols) == [expected_size]


def test_print_kitty_image_keeps_full_width_for_landscape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    png_path = tmp_path / "wide.png"
    png_path.write_bytes(_png_bytes(width=1800, height=900))

    assert _rendered_size_params(monkeypatch, png_path, terminal_cols=120) == ["c=100,r=25,C=1"]


@pytest.mark.parametrize("via_file", [False, True])
@pytest.mark.parametrize("terminal_rows", [10, 24, 80])
def test_print_kitty_image_reserves_tall_image_rows_before_following_text(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, via_file: bool, terminal_rows: int
) -> None:
    png_path = tmp_path / "tall.png"
    png_path.write_bytes(_png_bytes(width=303, height=1219))
    monkeypatch.setattr(terminal_image, "_supports_kitty_file_transmission", lambda: via_file)
    monkeypatch.setattr(terminal_image.shutil, "get_terminal_size", lambda: os.terminal_size((80, terminal_rows)))
    # Keep file transmission artifacts inside the test directory.
    mkstemp = terminal_image.tempfile.mkstemp
    monkeypatch.setattr(
        terminal_image.tempfile,
        "mkstemp",
        lambda *, prefix, suffix, dir: mkstemp(prefix=prefix, suffix=suffix, dir=str(tmp_path)),
    )

    output = io.StringIO()
    terminal_image.print_kitty_image(png_path, file=output)
    output.write("following text")

    payload = output.getvalue()
    assert "c=50,r=101,C=1" in payload
    # C=1 prevents automatic movement; real newlines scroll beyond the pane's
    # bottom instead of clamping the cursor while the image covers later text.
    assert payload.rsplit("\033\\", 1)[1] == "\n" * 102 + "following text"
    assert ("t=f" in payload) is via_file


def test_print_kitty_image_preserves_reserved_size_after_inline_shrink(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    png_path = tmp_path / "small.png"
    png_path.write_bytes(_png_bytes(width=180, height=360))
    monkeypatch.setattr(terminal_image, "shrink_image_bytes_for_inline_display", lambda data: _png_bytes(18, 36))

    output = io.StringIO()
    terminal_image.print_kitty_image(png_path, file=output)

    payload = output.getvalue()
    assert "c=20,r=20,C=1" in payload
    assert payload.rsplit("\033\\", 1)[1] == "\n" * 21


def test_print_kitty_image_falls_back_when_unsupported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    png_path = tmp_path / "photo.png"
    png_path.write_bytes(_png_bytes())

    monkeypatch.setattr(terminal_image, "supports_kitty_graphics", lambda: False)

    def _write_kitty_graphics(out: io.StringIO, encoded_data: str, *, size_param: str) -> None:
        raise AssertionError("should not render kitty graphics on unsupported terminal")

    monkeypatch.setattr(terminal_image, "_write_kitty_graphics", _write_kitty_graphics)

    output = io.StringIO()
    terminal_image.print_kitty_image(png_path, file=output)

    assert output.getvalue().strip() == f"[[Image: {png_path}]]"


def test_print_kitty_image_uses_inline_transmission_in_rex(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("HERDR_ENV", "KONSOLE_VERSION", "SSH_TTY", "SSH_CONNECTION", "HC_TERMINAL_ID", "HC_TERMINAL_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "rex")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setattr(terminal_image, "supports_kitty_graphics", supports_kitty_graphics.__wrapped__)
    monkeypatch.setattr(terminal_image, "_supports_kitty_file_transmission", _REAL_FILE_TRANSMISSION_DETECTION)

    png_path = tmp_path / "photo.png"
    data = _png_bytes()
    png_path.write_bytes(data)
    output = io.StringIO()
    terminal_image.print_kitty_image(png_path, file=output)

    payload = output.getvalue()
    assert "t=f" not in payload
    assert f";{base64.standard_b64encode(data).decode('ascii')}\033\\" in payload


def test_print_kitty_image_uses_file_transmission_when_supported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    png_path = tmp_path / "photo.png"
    png_path.write_bytes(_png_bytes())

    monkeypatch.setattr(terminal_image, "_supports_kitty_file_transmission", lambda: True)

    def _write_kitty_graphics(out: io.StringIO, encoded_data: str, *, size_param: str) -> None:
        raise AssertionError("inline transmission should not be used when file medium is available")

    monkeypatch.setattr(terminal_image, "_write_kitty_graphics", _write_kitty_graphics)

    output = io.StringIO()
    terminal_image.print_kitty_image(png_path, file=output)

    payload = output.getvalue()
    assert "\033_G" in payload and "t=f" in payload and payload.endswith("\n")
    # The escape sequence carries a base64 path, not the image bytes.
    control_and_data = payload.split("\033_G", 1)[1].split("\033\\", 1)[0]
    encoded_path = control_and_data.split(";", 1)[1]
    tmp_file = Path(base64.standard_b64decode(encoded_path).decode("utf-8"))
    assert tmp_file.exists()
    assert tmp_file.read_bytes() == _png_bytes()
    tmp_file.unlink()


def test_kitty_file_transmission_detection(monkeypatch: pytest.MonkeyPatch) -> None:
    detect = _REAL_FILE_TRANSMISSION_DETECTION
    monkeypatch.delenv("HC_TERMINAL_ID", raising=False)
    monkeypatch.delenv("HC_TERMINAL_SOCKET", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "ghostty")
    monkeypatch.setenv("TERM", "xterm-256color")
    assert detect()

    monkeypatch.setenv("SSH_CONNECTION", "10.0.0.1 1 10.0.0.2 22")
    assert not detect()

    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "WezTerm")
    assert not detect()


@pytest.mark.parametrize("herdr_marker", ["HC_TERMINAL_ID", "HC_TERMINAL_SOCKET"])
def test_print_kitty_image_uses_inline_transmission_in_herdr_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, herdr_marker: str
) -> None:
    for name in ("SSH_TTY", "SSH_CONNECTION", "HC_TERMINAL_ID", "HC_TERMINAL_SOCKET"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("TERM_PROGRAM", "ghostty")
    monkeypatch.setenv("TERM", "xterm-ghostty")
    monkeypatch.setenv(herdr_marker, "test-terminal")
    monkeypatch.setattr(terminal_image, "_supports_kitty_file_transmission", _REAL_FILE_TRANSMISSION_DETECTION)
    png_path = tmp_path / "photo.png"
    data = _png_bytes()
    png_path.write_bytes(data)

    output = io.StringIO()
    terminal_image.print_kitty_image(png_path, file=output)

    payload = output.getvalue()
    assert "t=f" not in payload
    assert f";{base64.standard_b64encode(data).decode('ascii')}\033\\" in payload
