"""Local token estimation.

There is no token-counting API available here, so token counts are estimated from text.
A flat ``chars / 4`` is close enough for English prose but wrong in two ways that matter:

- CJK text costs roughly one token per character, so ``chars / 4`` underestimates it ~3x.
- Code, JSON, and absolute paths are punctuation-dense and land nearer 3 chars/token.

So characters are weighted by script instead. The result is still an estimate; when a real
API usage report exists, prefer calibrating against it (see ``agent/context_usage.py``).
"""

from __future__ import annotations

import re

# Roughly one token per CJK character; Claude's tokenizer lands a little under 1.
_CJK_TOKENS_PER_CHAR = 0.7
# Latin text averages ~3.8 chars/token across prose and punctuation-dense code.
_LATIN_CHARS_PER_TOKEN = 3.8

# CJK ideographs, kana, hangul, and fullwidth/CJK punctuation.
_CJK_RUN = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uf900-\ufaff\uff00-\uffef]+")

# Every message carries role and structural framing on the wire beyond its text.
MESSAGE_OVERHEAD_TOKENS = 4

# A single image is billed well above its textual footprint; mirrors the compaction default.
IMAGE_TOKENS = 1600


def estimate_text_tokens(text: str) -> int:
    """Estimate the token count of ``text``, weighting CJK characters separately."""
    if not text:
        return 0

    cjk_chars = 0 if text.isascii() else sum(map(len, _CJK_RUN.findall(text)))
    latin_chars = len(text) - cjk_chars
    estimated = cjk_chars * _CJK_TOKENS_PER_CHAR + latin_chars / _LATIN_CHARS_PER_TOKEN
    return max(1, round(estimated))
