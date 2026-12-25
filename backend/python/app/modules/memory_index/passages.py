"""Passages of a part (retrieval-first B1, OW-17): the spans of its text that get a point each.

A part longer than one passage is split into windows that fit the embedder's and a reranker's input (about 512 tokens),
each ending at a paragraph, line, sentence or word break where one falls in its last quarter, and overlapping the one
before, so words cut at an edge are whole in one of them. A short part is one span over its whole text. Character
counts, not tokens: a token is about four characters of English, and a passage well under the window keeps a denser
script inside it too.
"""

from __future__ import annotations

# The splitter's identity: a change here changes every part's layout, and the projector writes each part again.
PASSAGE_VERSION = "p1"
PASSAGE_CHARS = 1600
OVERLAP_CHARS = 200
_BREAKS = ("\n\n", "\n", ". ", "? ", "! ", "; ", " ")


def passages(text: str, size: int = PASSAGE_CHARS, overlap: int = OVERLAP_CHARS) -> tuple[tuple[int, int], ...]:
    """The ``[start, end)`` spans of ``text``: one when it fits, else overlapping windows that cover all of it."""
    if not 0 <= overlap < size // 2:
        raise ValueError("the overlap is less than half a passage")
    if len(text) <= size:
        return ((0, len(text)),) if text else ()
    spans: list[tuple[int, int]] = []
    start = 0
    while True:
        end = min(start + size, len(text))
        if end < len(text):
            floor = start + (size * 3) // 4
            for brk in _BREAKS:
                at = text.rfind(brk, floor, end)
                if at != -1:
                    end = at + len(brk)
                    break
        spans.append((start, end))
        if end >= len(text):
            return tuple(spans)
        start = max(end - overlap, start + 1)
