"""Shared left-gutter and indentation grid for the interactive TUI.

Every TUI surface — transcript scrollback, status bar, live tails, queue,
prompt editor, completion menu, and bottom footer — aligns to a 2-column grid:

- L0 (Col 0 mark, Col 2 content): top-level conversation backbone (welcome rail,
  user prompt/message, assistant/thinking prose, compact sub-agent `▌` cards,
  fatal error, interrupt, recap, metadata, time marker, main status spinner,
  waiting arrow, task footer, queue header, prompt input/placeholder/continuation,
  completion menu, footer).
- L1 (Col 2 mark, Col 4 content): secondary execution items (tool calls and
  callbacks, developer attachments, retry errors, status-bar sub-agent rows,
  block-level tool results, queue items/divider).
- L2 (Col 4 mark, Col 6 / Col 12 content): nested details (status-bar sub-agent
  tool continuations at Col 4; tool arguments and textual outputs at Col 12).
"""

from __future__ import annotations

from klaude_code.const import MARKDOWN_LEFT_MARGIN

# One 1-cell leading mark + one trailing space.
GUTTER_WIDTH = MARKDOWN_LEFT_MARGIN
INDENT_STEP = 2

# L0: top-level mark at Col 0, content at Col 2.
L0_CONTENT_INDENT = GUTTER_WIDTH
L0_CONTENT_PAD = " " * L0_CONTENT_INDENT

# L1: secondary mark at Col 2, content at Col 4.
L1_MARK_INDENT = INDENT_STEP
L1_MARK_PAD = " " * L1_MARK_INDENT
L1_CONTENT_INDENT = L1_MARK_INDENT + GUTTER_WIDTH
L1_CONTENT_PAD = " " * L1_CONTENT_INDENT

# L2: nested mark at Col 4, content at Col 6 (or Col 12 for aligned tool subjects).
L2_MARK_INDENT = L1_CONTENT_INDENT
L2_MARK_PAD = " " * L2_MARK_INDENT

# 1-cell 4x2 (8-dot) Braille spinner frames (paired with one space to match GUTTER_WIDTH).
STATUS_SPINNER_FRAMES = ("⠋", "⠙", "⠸", "⢰", "⣠", "⣄", "⡆", "⠇")

# Prefix tokens on the shared grid.
STATUS_WAITING_PREFIX = "↳ "
STATUS_TASK_FOOTER_MARK = "◈"
STATUS_SUB_AGENT_STATIC_PREFIX = f"{L1_MARK_PAD}● "
STATUS_SUB_AGENT_ANIMATED_PLACEHOLDER = f"{L1_MARK_PAD}{STATUS_SPINNER_FRAMES[0]} "
STATUS_SUB_AGENT_PREFIX_WIDTH = len(STATUS_SUB_AGENT_ANIMATED_PLACEHOLDER)
