"""A file's lines read from its indexed text, for a file the code graph has no node for.

A file indexed as text (a build file, an interface definition, a config) has text blocks and no
spans. The tools that read code answer from those blocks instead of answering "No indexed code":
the lines are the file's own, and the result says they came from the indexed text.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

__all__ = ["NO_TEXT_NOTE", "TEXT_MODE", "TextLines", "text_lines_of"]

TEXT_MODE = "indexed_text"
# The most spans an outline of a text file lists, so a very large file cannot fill the model's context.
MAX_OUTLINE_SPANS = 400
OUTLINE_SPAN_LINES = 100


@dataclass
class TextLines:
    """The numbered lines of one file's text blocks.

    ``exact`` is True when every block carries the line it starts on (files indexed since the text route
    kept lines): the numbers are the file's. A file indexed before that has its blocks laid end to end,
    so its numbers count the stored text and may differ from the file's.
    """

    lines: dict[int, str]
    exact: bool

    @property
    def last(self) -> int:
        return max(self.lines, default=0)

    def text(self, first: int, last: int) -> str:
        """Lines ``first``..``last`` (inclusive); a line with no stored text in between was blank."""
        return "\n".join(self.lines.get(n, "") for n in range(first, last + 1))

    def numbered(self) -> list[tuple[int, str]]:
        return [(n, self.lines.get(n, "")) for n in range(1, self.last + 1)]

    @property
    def note(self) -> str:
        base = ("This file has no code index; these lines are read from its indexed text, so there are no "
                "symbols and the result carries none.")
        if self.exact:
            return base
        return (base + " Its text was indexed by an earlier reader that rewrites a file (list markers, flattened data, rendered "
                "markup), so these lines are a rendering and may not match the file, and their numbers count the stored text. "
                "Re-index the repository to read the file's own lines.")


_TEXT_KEYS = ("text", "row_natural_language_text", "table_summary")
NO_TEXT_NOTE = (
    "No text is stored for this file (it is empty, or not text), so there are no lines to read. "
    "Re-index it, or read the record itself."
)


def _block_text(block: dict[str, Any]) -> tuple[int | None, str] | None:
    data = block.get("data")
    if isinstance(data, dict):
        data = next((data[k] for k in _TEXT_KEYS if isinstance(data.get(k), str) and data[k]), None)
    if not isinstance(data, str) or not data:
        return None
    meta = block.get("citation_metadata") or {}
    line = meta.get("line_number") if isinstance(meta, dict) else None
    return (line if isinstance(line, int) and line > 0 else None), data


def text_lines_of(record: dict[str, Any]) -> TextLines | None:
    """The text lines of a stored record, or None when it holds no text block."""
    containers = record.get("block_containers") or {}
    def ordered(items: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        found = [b for b in items or [] if isinstance(b, dict)]
        return sorted(found, key=lambda b: b.get("index") if isinstance(b.get("index"), int) else 0)

    blocks = [*ordered(containers.get("blocks")), *ordered(containers.get("block_groups"))]
    pieces = [piece for b in blocks if (piece := _block_text(b))]
    if not pieces:
        return None
    exact = all(line is not None for line, _ in pieces)
    lines: dict[int, str] = {}
    next_line = 1
    for start, text in pieces:
        first = start if exact and start is not None else next_line
        for offset, part in enumerate(text.split("\n")):
            number = first + offset
            # A line longer than a block was cut across blocks: the next one starts on the line the last ended on.
            lines[number] = lines[number] + part if offset == 0 and number in lines else part
        next_line = first + text.count("\n") + 1
    return TextLines(lines, exact)


def outline_spans(found: TextLines) -> tuple[list[dict[str, Any]], bool]:
    """``(spans, truncated)``: the file cut every ``OUTLINE_SPAN_LINES`` lines, each with its first non-blank line."""
    spans: list[dict[str, Any]] = []
    last = found.last
    for first in range(1, last + 1, OUTLINE_SPAN_LINES):
        end = min(first + OUTLINE_SPAN_LINES - 1, last)
        head = next((found.lines[n].strip() for n in range(first, end + 1) if found.lines.get(n, "").strip()), "")
        spans.append({"lines": f"{first}-{end}", "first_line": head[:200]})
        if len(spans) >= MAX_OUTLINE_SPANS:
            return spans, end < last
    return spans, False
