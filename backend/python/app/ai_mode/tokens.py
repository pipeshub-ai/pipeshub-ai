"""One token estimate for everything that sizes a Private-mode call, so the evidence cutter and the prompt builder
agree on what fits.

It errs high on purpose: about four ASCII characters per token, and one token for every other character, which
over-counts most scripts a little. Over-counting leaves room; under-counting overflows a small context window.
"""

from __future__ import annotations


def estimate_tokens(text: str) -> int:
    if not text:
        return 0
    ascii_chars = sum(1 for ch in text if ch.isascii())
    return -(-ascii_chars // 4) + (len(text) - ascii_chars)
