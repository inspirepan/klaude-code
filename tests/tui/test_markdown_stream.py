from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any, cast

import pytest
from prompt_toolkit.patch_stdout import StdoutProxy
from rich.console import Console
from rich.text import Text
from rich.theme import Theme

from klaude_code.tui.components.rich.markdown import MarkdownStream

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")


def _make_stream(*, width: int = 80, scrollback_write_sink: Any = None) -> MarkdownStream:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.thinking": "dim",
            "markdown.thinking.tag": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    console = Console(file=io.StringIO(), force_terminal=True, width=width, theme=theme)
    return MarkdownStream(
        console=console,
        theme=theme,
        left_margin=2,
        mark=">",
        mark_style="bold",
        scrollback_write_sink=scrollback_write_sink,
    )


def test_candidate_stable_line_incomplete_fence_is_zero() -> None:
    stream = _make_stream()
    assert stream.compute_candidate_stable_line("```py\nprint(1)\n") == 0


def test_split_source_stabilizes_only_before_last_block() -> None:
    stream = _make_stream()
    text = "hello\n\nworld"
    stable_source, live_source, stable_line = stream.split_blocks(text, final=False)

    assert stable_line > 0
    assert stable_source
    assert live_source
    assert stable_source + live_source == text


def test_split_source_stabilizes_completed_bullet_items_before_live_item() -> None:
    stream = _make_stream()
    text = "- first\n- second"

    stable_source, live_source, stable_line = stream.split_blocks(text, final=False)

    assert stable_line == 1
    assert stable_source == "- first\n"
    assert live_source == "- second"
    assert stable_source + live_source == text


def test_split_source_stabilizes_completed_ordered_items_before_live_item() -> None:
    stream = _make_stream()
    text = "1. first\n2. second"

    stable_source, live_source, stable_line = stream.split_blocks(text, final=False)

    assert stable_line == 1
    assert stable_source == "1. first\n"
    assert live_source == "2. second"
    assert stable_source + live_source == text


def test_message_starting_with_list_has_no_rendered_leading_blank_line() -> None:
    stream = _make_stream()

    ansi, _ = stream.render_stable_ansi("- first\n- second", has_live_suffix=False, final=True)
    plain = _ANSI_ESCAPE_RE.sub("", ansi)

    assert plain.splitlines()[0].startswith("> ")
    assert "• first" in plain.splitlines()[0]


def test_stable_scrollback_write_invokes_sink() -> None:
    writes: list[None] = []
    stream = _make_stream(scrollback_write_sink=lambda: writes.append(None))

    stream.update("hello", final=True)

    assert writes == [None]


@pytest.mark.parametrize("url", ["https://example.com/page", "file:///tmp/example.py"])
def test_markdown_stream_preserves_explicit_hyperlinks(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = _make_stream()

    with stream.console.capture() as capture:
        stream.update(f"[Linked target]({url})\n\nNext block", final=False)
        stream.update(f"[Linked target]({url})\n\nNext block", final=True)

    output = capture.get()
    assert re.search(r"\x1b\]8;[^;]*;" + re.escape(url) + r"\x1b\\", output)
    assert "Linked target" in output


@pytest.mark.parametrize("url", ["javascript:alert(1)", "vbscript:msgbox(1)", "data:text/html,test"])
def test_markdown_file_link_support_keeps_unsafe_links_disabled(url: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERM", "xterm-256color")
    stream = _make_stream()

    with stream.console.capture() as capture:
        stream.update(f"[File](file:///tmp/example.py) [Unsafe]({url})", final=True)

    output = capture.get()
    assert re.search(r"\x1b\]8;[^;]*;file:///tmp/example\.py\x1b\\", output)
    assert not re.search(r"\x1b\]8;[^;]*;" + re.escape(url), output)


def test_split_source_keeps_multiline_list_item_live_until_next_item() -> None:
    stream = _make_stream()
    unfinished_text = "- first\n  continuation"
    completed_text = "- first\n  continuation\n- second"

    stable_source, live_source, stable_line = stream.split_blocks(unfinished_text, final=False)

    assert stable_line == 0
    assert stable_source == ""
    assert live_source == unfinished_text

    stable_source, live_source, stable_line = stream.split_blocks(completed_text, final=False)

    assert stable_line == 2
    assert stable_source == "- first\n  continuation\n"
    assert live_source == "- second"
    assert stable_source + live_source == completed_text


def test_split_source_stabilizes_nested_list_item_when_next_top_level_item_starts() -> None:
    stream = _make_stream()
    text = "- parent\n  - child\n- next"

    stable_source, live_source, stable_line = stream.split_blocks(text, final=False)

    assert stable_line == 2
    assert stable_source == "- parent\n  - child\n"
    assert live_source == "- next"
    assert stable_source + live_source == text


def test_split_source_keeps_ordered_item_live_when_trailing_line_may_be_marker_prefix() -> None:
    stream = _make_stream()
    text = "1. first\n2"

    stable_source, live_source, stable_line = stream.split_blocks(text, final=False)

    assert stable_line == 0
    assert stable_source == ""
    assert live_source == text


def test_update_matches_direct_render_when_bullet_items_stabilize_incrementally() -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    text = "- first\n- second\n- third"

    streamed_out = io.StringIO()
    streamed_console = Console(file=streamed_out, force_terminal=True, width=80, theme=theme)
    streamed = MarkdownStream(console=streamed_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    streamed.min_delay = 0
    streamed.update("- first\n- second", final=False)
    streamed.update(text, final=True)

    direct_out = io.StringIO()
    direct_console = Console(file=direct_out, force_terminal=True, width=80, theme=theme)
    direct = MarkdownStream(console=direct_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    direct.min_delay = 0
    direct.update(text, final=True)

    streamed_plain = _ANSI_ESCAPE_RE.sub("", streamed_out.getvalue())
    direct_plain = _ANSI_ESCAPE_RE.sub("", direct_out.getvalue())
    assert streamed_plain == direct_plain
    assert "• first" in streamed_plain
    assert "• second" in streamed_plain
    assert "• third" in streamed_plain


def test_update_matches_direct_render_when_ordered_items_stabilize_incrementally() -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    text = "1. first\n2. second\n3. third"

    streamed_out = io.StringIO()
    streamed_console = Console(file=streamed_out, force_terminal=True, width=80, theme=theme)
    streamed = MarkdownStream(console=streamed_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    streamed.min_delay = 0
    streamed.update("1. first\n2. second", final=False)
    streamed.update(text, final=True)

    direct_out = io.StringIO()
    direct_console = Console(file=direct_out, force_terminal=True, width=80, theme=theme)
    direct = MarkdownStream(console=direct_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    direct.min_delay = 0
    direct.update(text, final=True)

    streamed_plain = _ANSI_ESCAPE_RE.sub("", streamed_out.getvalue())
    direct_plain = _ANSI_ESCAPE_RE.sub("", direct_out.getvalue())
    assert streamed_plain == direct_plain
    assert "1 first" in streamed_plain
    assert "2 second" in streamed_plain
    assert "3 third" in streamed_plain


def test_update_preserves_loose_nested_top_level_list_titles_when_streaming() -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    apple = "- 苹果\n  - 原产地：中亚地区\n  - 主要品种\n    - 红富士\n      - 口感：脆甜多汁\n\n"
    banana = "- 香蕉\n  - 原产地：东南亚\n  - 主要品种\n    - 卡文迪什\n      - 口感：甜糯绵软\n\n"
    orange = "- 橙子\n  - 原产地：中国\n"
    text = apple + banana + orange

    streamed_out = io.StringIO()
    streamed_console = Console(file=streamed_out, force_terminal=True, width=100, theme=theme)
    streamed = MarkdownStream(console=streamed_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    streamed.min_delay = 0
    streamed.update(apple + "- 香蕉", final=False)
    streamed.update(text, final=True)

    direct_out = io.StringIO()
    direct_console = Console(file=direct_out, force_terminal=True, width=100, theme=theme)
    direct = MarkdownStream(console=direct_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    direct.min_delay = 0
    direct.update(text, final=True)

    streamed_plain = _ANSI_ESCAPE_RE.sub("", streamed_out.getvalue())
    direct_plain = _ANSI_ESCAPE_RE.sub("", direct_out.getvalue())
    assert streamed_plain == direct_plain
    assert "• 苹果" in streamed_plain
    assert "• 香蕉" in streamed_plain
    assert "• 橙子" in streamed_plain


def test_update_does_not_write_synchronized_output_sequences_when_not_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.tui.components.rich import markdown as markdown_module

    monkeypatch.setattr(markdown_module, "MARKDOWN_STREAM_LIVE_REPAINT_ENABLED", True)

    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=80, theme=theme)
    live_calls: list[object] = []

    def _sink(renderable: object) -> None:
        live_calls.append(renderable)

    stream = MarkdownStream(console=console, theme=theme, live_sink=_sink, left_margin=0)
    stream.min_delay = 0

    stream.update("Para 1\n\nPara 2", final=False)
    captured = out.getvalue()

    assert "\x1b[?2026h" not in captured
    assert "\x1b[?2026l" not in captured
    assert live_calls


def test_update_does_not_write_synchronized_output_sequences_through_stdout_proxy() -> None:
    """When console.file is a patched-stdout proxy, writes are re-emitted
    later inside the proxy's own DEC-2026 frame. Embedded 2026 sequences
    would terminate that frame early (DEC modes do not nest), so the stream
    must not emit them."""

    class _FakeStdoutProxy(StdoutProxy):
        def __init__(self, sink: io.StringIO) -> None:  # pyright: ignore[reportMissingSuperCall]
            # Skip StdoutProxy.__init__: no flush thread / real output needed.
            self._sink = sink

        def write(self, data: str) -> int:
            self._sink.write(data)
            return len(data)

        def flush(self) -> None:
            return None

        def isatty(self) -> bool:
            return True

    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=cast(Any, _FakeStdoutProxy(out)), force_terminal=True, width=80, theme=theme)
    stream = MarkdownStream(console=console, theme=theme, live_sink=lambda _: None, left_margin=0)
    stream.min_delay = 0

    stream.update("Para 1\n\nPara 2", final=False)
    stream.update("Para 1\n\nPara 2\n", final=True)
    captured = out.getvalue()

    assert "\x1b[?2026h" not in captured
    assert "\x1b[?2026l" not in captured
    assert "Para 1" in captured


def test_update_sets_live_renderable_without_stable_block() -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=80, theme=theme)
    live_calls: list[object] = []

    def _sink(renderable: object) -> None:
        live_calls.append(renderable)

    stream = MarkdownStream(console=console, theme=theme, live_sink=_sink, left_margin=0)
    stream.min_delay = 0

    stream.update("Single block", final=False)

    assert out.getvalue() == ""
    # When there is no stable block yet, the stream does not update the live area.
    assert live_calls == []


def test_update_applies_mark_to_live_when_all_live() -> None:
    live_calls: list[object] = []

    def _sink(renderable: object) -> None:
        live_calls.append(renderable)

    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.thinking": "dim",
            "markdown.thinking.tag": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    console = Console(file=io.StringIO(), force_terminal=True, width=80, theme=theme)
    stream = MarkdownStream(console=console, theme=theme, live_sink=_sink, left_margin=2, mark=">", mark_style="bold")
    stream.min_delay = 0

    stream.update("hello", final=False)

    # Same as above: without any stable block, we don't emit a live renderable.
    assert live_calls == []


def test_stable_chunk_print_does_not_pass_trailing_newline_to_rich(monkeypatch: pytest.MonkeyPatch) -> None:
    stream = _make_stream()
    stream.min_delay = 0

    original_print = stream.console.print
    calls: list[tuple[str, str]] = []

    def _print_spy(*objects: Any, end: str = "\n", **kwargs: Any) -> None:
        first = objects[0] if objects else ""
        plain = first.plain if isinstance(first, Text) else str(first)
        calls.append((plain, end))
        original_print(*objects, end=end, **kwargs)

    monkeypatch.setattr(stream.console, "print", _print_spy)

    stream.update("Intro\n\n- item", final=False)

    assert calls
    assert all(not (plain.endswith("\n") and end) for plain, end in calls)


def test_update_invokes_image_callback_for_local_svg(tmp_path: Path) -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=80, theme=theme)
    displayed: list[str] = []
    captions: list[str | None] = []

    def _on_image(path: str, caption: str | None) -> None:
        displayed.append(path)
        captions.append(caption)

    stream = MarkdownStream(console=console, theme=theme, left_margin=0, image_callback=_on_image)

    svg_path = tmp_path / "render-mermaid-arch.svg"
    svg_path.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')

    stream.update(f"![Mermaid 架构图]({svg_path})", final=True)

    assert displayed == [str(svg_path)]
    assert captions == ["Mermaid 架构图"]


def test_update_renders_local_image_markdown_placeholder_with_name(tmp_path: Path) -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=80, theme=theme)
    displayed: list[str] = []
    captions: list[str | None] = []

    def _on_image(path: str, caption: str | None) -> None:
        displayed.append(path)
        captions.append(caption)

    stream = MarkdownStream(console=console, theme=theme, left_margin=0, image_callback=_on_image)

    svg_path = tmp_path / "render-mermaid-test-flow.png"
    svg_path.write_bytes(b"\x89PNG\r\n\x1a\n")

    alt = "FlowCaption"
    stream.update(f"![{alt}]({svg_path})", final=True)

    rendered_compact = "".join(out.getvalue().split())
    expected_compact = "".join(f"![{alt}]({svg_path})".split())
    assert expected_compact in rendered_compact
    assert displayed == [str(svg_path)]
    assert captions == [alt]


def test_render_stable_ansi_preserves_ordered_item_before_local_image(tmp_path: Path) -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=120, theme=theme)
    stream = MarkdownStream(console=console, theme=theme, left_margin=0)

    flow = tmp_path / "flow.png"
    seq = tmp_path / "seq.png"
    flow.write_bytes(b"\x89PNG\r\n\x1a\n")
    seq.write_bytes(b"\x89PNG\r\n\x1a\n")

    source = f"1) Flowchart\n![Flow]({flow})\n2) Sequence Diagram\n![Sequence]({seq})\n"

    ansi, _ = stream.render_stable_ansi(source, has_live_suffix=False, final=True)
    compact = "".join(_ANSI_ESCAPE_RE.sub("", ansi).split())
    flow_text_idx = compact.index("Flowchart")
    flow_image_idx = compact.index("".join(f"![Flow]({flow})".split()))
    seq_text_idx = compact.index("SequenceDiagram")
    seq_image_idx = compact.index("".join(f"![Sequence]({seq})".split()))

    assert flow_text_idx < flow_image_idx < seq_text_idx < seq_image_idx


def test_update_does_not_invoke_image_callback_for_live_only_image_block(tmp_path: Path) -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )
    out = io.StringIO()
    console = Console(file=out, force_terminal=True, width=80, theme=theme)
    live_calls: list[object] = []
    displayed: list[str] = []
    captions: list[str | None] = []

    def _sink(renderable: object) -> None:
        live_calls.append(renderable)

    def _on_image(path: str, caption: str | None) -> None:
        displayed.append(path)
        captions.append(caption)

    stream = MarkdownStream(console=console, theme=theme, live_sink=_sink, left_margin=0, image_callback=_on_image)
    stream.min_delay = 0

    svg_path = tmp_path / "live-image.svg"
    svg_path.write_text('<svg xmlns="http://www.w3.org/2000/svg"></svg>')

    stream.update(f"![Live 图]({svg_path})", final=False)

    assert displayed == []
    assert captions == []
    assert live_calls == []


def test_update_does_not_drop_ordered_list_item_after_incomplete_marker_prefix() -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )

    text = "9. a\n\n4. b\n\n---"

    streamed_out = io.StringIO()
    streamed_console = Console(file=streamed_out, force_terminal=True, width=80, theme=theme)
    streamed = MarkdownStream(console=streamed_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    streamed.min_delay = 0
    streamed.update("9. a\n\n4", final=False)
    streamed.update(text, final=True)

    direct_out = io.StringIO()
    direct_console = Console(file=direct_out, force_terminal=True, width=80, theme=theme)
    direct = MarkdownStream(console=direct_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    direct.min_delay = 0
    direct.update(text, final=True)

    streamed_plain = _ANSI_ESCAPE_RE.sub("", streamed_out.getvalue())
    direct_plain = _ANSI_ESCAPE_RE.sub("", direct_out.getvalue())
    assert streamed_plain == direct_plain
    assert "10 b" in streamed_plain


def test_update_preserves_numbered_heading_after_prefix_frame() -> None:
    theme = Theme(
        {
            "markdown.code.border": "dim",
            "markdown.code.block": "dim",
            "markdown.h1": "bold",
            "markdown.h2.border": "dim",
            "markdown.hr": "dim",
        }
    )

    text = (
        "1. **开启 Gateway 代理 + TCP**\n"
        "\n"
        "2. **创建 Network Allow 规则（放行你的 SSH）**\n"
        "\n"
        "3. **检查 WARP Device Profile 的 Split Tunnel**\n"
    )
    cut = text.index("\n\n2") + 3  # stream frame ends at an incomplete list marker prefix: "...\n\n2"

    streamed_out = io.StringIO()
    streamed_console = Console(file=streamed_out, force_terminal=True, width=100, theme=theme)
    streamed = MarkdownStream(console=streamed_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    streamed.min_delay = 0
    streamed.update(text[:cut], final=False)
    streamed.update(text, final=True)

    direct_out = io.StringIO()
    direct_console = Console(file=direct_out, force_terminal=True, width=100, theme=theme)
    direct = MarkdownStream(console=direct_console, theme=theme, left_margin=0, live_sink=lambda _: None)
    direct.min_delay = 0
    direct.update(text, final=True)

    streamed_plain = _ANSI_ESCAPE_RE.sub("", streamed_out.getvalue())
    direct_plain = _ANSI_ESCAPE_RE.sub("", direct_out.getvalue())
    assert streamed_plain == direct_plain
    assert "创建 Network Allow 规则（放行你的 SSH）" in streamed_plain


def test_effective_min_delay_scales_with_buffer_size() -> None:
    from klaude_code.const import MARKDOWN_STREAM_ADAPTIVE_DELAY_CHARS, MARKDOWN_STREAM_MAX_DELAY_S

    stream = _make_stream()

    # Below the adaptive threshold the base cadence is preserved.
    assert stream._effective_min_delay(1) == stream.min_delay
    assert stream._effective_min_delay(MARKDOWN_STREAM_ADAPTIVE_DELAY_CHARS) == stream.min_delay

    # Past the threshold the interval grows linearly with buffer size...
    assert stream._effective_min_delay(MARKDOWN_STREAM_ADAPTIVE_DELAY_CHARS * 3) == pytest.approx(stream.min_delay * 3)

    # ...and is capped so very long messages still repaint at least once per second.
    assert stream._effective_min_delay(MARKDOWN_STREAM_ADAPTIVE_DELAY_CHARS * 10_000) == MARKDOWN_STREAM_MAX_DELAY_S


@pytest.mark.parametrize("chunk_size", [1, 7, 29])
def test_streaming_mixed_blocks_matches_full_document_ansi(chunk_size: int, monkeypatch: pytest.MonkeyPatch) -> None:
    from klaude_code.tui.components.rich import install_rich_cjk_wrap_patch

    install_rich_cjk_wrap_patch()
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("COLUMNS", raising=False)
    source = (
        "# 标题\n\n"
        "中文和 ASCII **加粗** 以及 `inline`。一行再长一些，让它在当前宽度换行。\n\n"
        "> 引用里的项目\n> - 苹果\n>   - 青苹果\n> - 梨\n\n"
        "- [x] 第一项\n- 第二项\n\n    空行后的内容\n\n"
        "```python\n# 中文注释\ndef example(x=1):\n    return x * 2\n```\n\n"
        "9. 上一项\n   - 子项\n\n4. 下一项\n\n   ```python\n   print('你好')\n   ```\n\n"
        "`````markdown\n```go\nfunc hello() { }\n```\n`````\n\n"
        "最后一段（长中文说明和路径 src/klaude_code/tui/renderer.py）。\n"
    )
    streamed = _make_stream(width=61)
    for end in range(chunk_size, len(source), chunk_size):
        streamed.when = 0
        streamed.update(source[:end])
    streamed.update(source, final=True)

    full = _make_stream(width=61)
    full.update(source, final=True)
    assert isinstance(streamed.console.file, io.StringIO)
    assert isinstance(full.console.file, io.StringIO)
    assert "\x1b[" in full.console.file.getvalue()
    assert streamed.console.file.getvalue() == full.console.file.getvalue()


@pytest.mark.parametrize("code_theme", ["ansi_light", "ansi_dark", "monokai"])
def test_code_block_renders_without_side_borders_or_trailing_spaces(code_theme: str) -> None:
    from klaude_code.tui.components.rich.markdown import NoInsetMarkdown

    source = "```bash\ncd /private/tmp && trash \\\n  agent-platform-ui/image \\\n  agent-platform-ui/main\n```\n"
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, color_system="truecolor", width=60)
    console.print(NoInsetMarkdown(source, code_theme=code_theme))

    plain_lines = _ANSI_ESCAPE_RE.sub("", buf.getvalue()).splitlines()
    assert len(plain_lines) == 5
    assert plain_lines[0].startswith("── bash ")
    assert plain_lines[0].endswith("─")
    assert plain_lines[1] == "cd /private/tmp && trash \\"
    assert plain_lines[2] == "  agent-platform-ui/image \\"
    assert plain_lines[3] == "  agent-platform-ui/main"
    assert set(plain_lines[4]) == {"─"}
    assert len(plain_lines[0]) == len(plain_lines[4]) == len("  agent-platform-ui/image \\")
    assert all(ch not in "\n".join(plain_lines) for ch in ("│", "╭", "╮", "╰", "╯"))


def test_code_block_handles_plain_fence_thinking_and_narrow_width() -> None:
    from klaude_code.tui.components.rich.markdown import NoInsetMarkdown, ThinkingMarkdown

    plain_buf = io.StringIO()
    Console(file=plain_buf, force_terminal=False, width=40).print(NoInsetMarkdown("```\nhello\n```\n"))
    plain_lines = plain_buf.getvalue().splitlines()
    assert plain_lines == ["────────────────", "hello", "────────────────"]

    thinking_buf = io.StringIO()
    Console(file=thinking_buf, force_terminal=False, width=40).print(ThinkingMarkdown("```py\nx = 1\n```\n"))
    thinking_lines = thinking_buf.getvalue().splitlines()
    assert thinking_lines == ["── py ──────────", "x = 1", "────────────────"]

    narrow_buf = io.StringIO()
    Console(file=narrow_buf, force_terminal=False, width=6).print(NoInsetMarkdown("```typescript\na = 1\n```\n"))
    narrow_lines = narrow_buf.getvalue().splitlines()
    assert narrow_lines[0] == "types…"
    assert narrow_lines[1] == "a = 1"
    assert set(narrow_lines[-1]) == {"─"}
    assert all(len(line) <= 6 for line in narrow_lines)
