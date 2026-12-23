"""The camelCase / snake_case words of code, added to its BM25 text so a query for "fetch" finds ``fetchRecord``.

The parser stores them on each block; an embedding unit cut from a long block takes them from its own text.
"""
from __future__ import annotations

import re

__all__ = ["subtokenise"]

_SUBTOKEN_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z][a-z]+|[a-z]+|\d+")


def subtokenise(text: str) -> str:
    """The distinct subtokens of ``text`` longer than two characters, lower-cased, sorted and space-separated."""
    tokens = {t.lower() for t in _SUBTOKEN_RE.findall(text) if len(t) > 2}
    return " ".join(sorted(tokens))
