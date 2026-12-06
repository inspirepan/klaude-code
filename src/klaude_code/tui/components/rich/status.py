from __future__ import annotations

from collections.abc import Callable

from rich.cells import cell_len
from rich.console import Console, ConsoleOptions, Group, RenderableType, RenderResult
from rich.measure import Measurement
from rich.text import Text


class DynamicText:
    """Renderable that materializes a Text instance at render time.

    This is useful for status line elements that should refresh without
    requiring explicit spinner_update calls (e.g. elapsed time).
    """

    def __init__(
        self,
        factory: Callable[[], Text],
        *,
        min_width_cells: int = 0,
    ) -> None:
        self._factory = factory
        self.min_width_cells = min_width_cells

    @property
    def plain(self) -> str:
        return self.snapshot().plain

    def snapshot(self) -> Text:
        return self._factory()

    def __rich_measure__(self, console: Console, options: ConsoleOptions) -> Measurement:
        # Ensure Table/grid layout allocates a stable width for this renderable.
        text = self.snapshot()
        measured = Measurement.get(console, options, text)
        min_width = max(measured.minimum, self.min_width_cells)
        max_width = max(measured.maximum, self.min_width_cells)

        limit = getattr(options, "max_width", options.size.width)
        max_width = min(max_width, limit)
        min_width = min(min_width, max_width)
        return Measurement(min_width, max_width)

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        yield self.snapshot()


class ResponsiveDynamicText(DynamicText):
    """Status text with a second, shorter form for when the line runs out of room.

    This is the terminal-width axis, spelled `narrow` to keep it distinct from the
    transcript detail level in `tui.transcript_detail` -- both can apply at once.
    """

    def __init__(
        self,
        factory: Callable[[], Text],
        narrow_factory: Callable[[], Text],
        *,
        min_width_cells: int = 0,
    ) -> None:
        super().__init__(factory, min_width_cells=min_width_cells)
        self._narrow_factory = narrow_factory

    def render(self, *, narrow: bool) -> Text:
        if narrow:
            return self._narrow_factory()
        return self._factory()


def truncate_right(text: Text, max_cells: int, *, console: Console, ellipsis: str = "…") -> Text:
    """Right-truncate Text to fit within max_cells."""
    del console
    max_cells = max(0, int(max_cells))
    if max_cells == 0:
        return Text("")

    if cell_len(text.plain) <= max_cells:
        return text

    truncated = text.copy()
    truncated.truncate(max_cells, overflow="ellipsis", pad=False)
    if ellipsis != "…":
        plain = truncated.plain
        if plain.endswith("…"):
            truncated = Text.assemble(truncated[:-1], Text(ellipsis, style=truncated.style or text.style))
    return truncated


def _render_single_line_text(renderable: RenderableType, *, console: Console, options: ConsoleOptions) -> Text:
    lines = console.render_lines(renderable, options, pad=False)
    if not lines:
        return Text("")

    text = Text()
    for segment in lines[0]:
        if segment.control:
            continue
        if segment.text:
            text.append(segment.text, style=segment.style)
    return text


def _render_right_text(
    renderable: RenderableType,
    *,
    console: Console,
    options: ConsoleOptions,
    narrow: bool,
) -> Text:
    if isinstance(renderable, ResponsiveDynamicText):
        return renderable.render(narrow=narrow)
    return _render_single_line_text(renderable, console=console, options=options)


def _render_metadata_line(
    metadata_text: RenderableType | None,
    *,
    console: Console,
    line_options: ConsoleOptions,
    max_width: int,
) -> Text:
    if metadata_text is None:
        return Text("")

    full = _render_right_text(metadata_text, console=console, options=line_options, narrow=False)
    if cell_len(full.plain) <= max_width:
        return full

    narrow = _render_right_text(metadata_text, console=console, options=line_options, narrow=True)
    if cell_len(narrow.plain) <= max_width:
        return narrow
    return truncate_right(narrow, max(1, max_width), console=console)


class StackedStatusText:
    """Renderable [status..., metadata] fitted to the terminal width."""

    def __init__(
        self,
        metadata_text: RenderableType | None = None,
        status_lines: tuple[RenderableType, ...] = (),
    ) -> None:
        self._metadata_text = metadata_text
        self._status_lines = status_lines

    def __rich_console__(self, console: Console, options: ConsoleOptions) -> RenderResult:
        max_width = max(1, getattr(options, "max_width", options.size.width))
        line_options = options.update(no_wrap=True, overflow="ellipsis", height=1)

        lines: list[Text] = []
        for status_line in self._status_lines:
            line = _render_single_line_text(
                status_line,
                console=console,
                options=line_options.update(max_width=max_width),
            )
            if line.plain:
                lines.append(line)

        lines.append(
            _render_metadata_line(
                self._metadata_text,
                console=console,
                line_options=line_options,
                max_width=max_width,
            )
        )

        if len(lines) == 1:
            yield lines[0]
        else:
            yield Group(*lines)
