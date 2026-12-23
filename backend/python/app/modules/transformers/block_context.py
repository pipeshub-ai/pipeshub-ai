"""The context a block is indexed under: the headings above it, for a table row its table's caption or sheet and
the column names its text leaves out, and its record's title when the caller passes one (only for a record whose
points no other record shares; see ``vectorstore._own_record_name``).

A terse block ("Washout: 16 weeks.", a key-parameters row) names neither the record nor the subject it
belongs to, so a search for "washout period of <drug> in study <id>" matched only its record's title and
boilerplate, never the block that holds the value. Embedding the block (dense and sparse) under this line
puts those words in front of the index. Only the index sees it: the stored, shown and cited text stays the
block itself.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from app.models.blocks import BlockSubType, BlockType, DataFormat, GroupType

if TYPE_CHECKING:
    from collections.abc import Sequence

    from app.models.blocks import Block, BlockGroup

SEPARATOR = " > "
_HEADING_MARK = re.compile(r"^(#{1,6})\s+(\S.*)$")
_TOKENS = re.compile(r"\w+")


def _tokens(text: str) -> list[str]:
    # An apostrophe joins its word ("Investigator's" and "Investigators" are one token).
    return _TOKENS.findall(text.casefold().replace("'", "").replace("\u2019", ""))


def _repeats(part: str, title: list[str]) -> bool:
    """*part* is a run of whole words of the title ("Dose" is not in "Overdose guidance", "1" not in "SAL-157")."""
    words = _tokens(part)
    n = len(words)
    return bool(n) and any(title[i:i + n] == words for i in range(len(title) - n + 1))


def _heading(block: Block) -> tuple[int | None, str] | None:
    """``(level, text)`` when *block* opens a section; the level is None when the parser kept none."""
    data = getattr(block, "data", None)
    if getattr(block, "type", None) != BlockType.TEXT or not isinstance(data, str):
        return None
    first = data[:512].strip().split("\n", 1)[0].strip()
    level = getattr(block, "heading_level", None)
    heading = getattr(block, "sub_type", None) == BlockSubType.HEADING
    marked = _HEADING_MARK.match(first) if heading or isinstance(level, int) or getattr(block, "format", None) == DataFormat.MARKDOWN else None
    text = marked.group(2).strip() if marked else first
    if isinstance(level, int) and not isinstance(level, bool) and text:
        return level, text
    if marked:
        return len(marked.group(1)), text
    if heading and first:
        return None, first
    return None


def block_contexts(
    record_name: str | None, blocks: Sequence[Block], groups: Sequence[BlockGroup],
) -> tuple[dict[int, str], dict[int, str]]:
    """``(block index -> context, group index -> context)`` for the whole record.

    *blocks* and *groups* must be the record's full lists, in order: a partial update re-embeds only the
    changed blocks, and the heading above one is usually not among them.
    """
    title = record_name.strip() if isinstance(record_name, str) else ""
    title_words = _tokens(title)
    groups_by_index = {g.index: g for g in groups if getattr(g, "index", None) is not None}
    tables = {g.index: g for g in groups if getattr(g, "index", None) is not None and getattr(g, "type", None) == GroupType.TABLE}
    stack: list[tuple[int, str]] = []
    by_block: dict[int, str] = {}
    by_group: dict[int, str] = {}
    for block in blocks:
        heading = _heading(block)
        if heading is not None:
            # The block opens a section: the peers and deeper sections before it close first, so its own context is
            # only its surviving ancestors (a parser that merges "# Safety" with its paragraph must not file it under
            # the "# Dosing" section above).
            level = heading[0] if heading[0] is not None else (stack[-1][0] if stack else 1)
            while stack and stack[-1][0] >= level:
                stack.pop()
        cited = getattr(getattr(block, "citation_metadata", None), "section_title", None)
        path = [cited.strip()] if isinstance(cited, str) and cited.strip() else [text for _, text in stack]
        parts = [title] if title else []
        parts += [p for p in path if _tokens(p) and not _repeats(p, title_words)]
        table = tables.get(getattr(block, "parent_index", None)) if getattr(block, "type", None) == BlockType.TABLE_ROW else None
        if table is not None:
            meta = getattr(table, "table_metadata", None)
            # A spreadsheet table keeps its sheet and headers in its data, and sits in a SHEET group.
            tdata = getattr(table, "data", None)
            tdata = tdata if isinstance(tdata, dict) else {}
            parent = groups_by_index.get(getattr(table, "parent_index", None))
            sheet = tdata.get("sheet_name") or (
                getattr(parent, "name", None) if getattr(parent, "type", None) == GroupType.SHEET else None)
            captions = [c.strip() for c in dict.fromkeys([*((meta.captions or []) if meta else []), getattr(table, "name", None), sheet])
                        if isinstance(c, str) and c.strip()]
            by_group.setdefault(table.index, SEPARATOR.join(parts + captions))
            data = getattr(block, "data", None)
            row = data.get("row_natural_language_text") if isinstance(data, dict) else None
            row = row if isinstance(row, str) else ""
            # Most parsers already write "Header: value" rows; only what the row leaves out is added.
            parts += [c for c in captions if c not in row]
            headers = (meta.column_names if meta else None) or tdata.get("column_headers") or []
            missing = [c.strip() for c in headers if isinstance(c, str) and c.strip() and c.strip() not in row]
            if missing:
                parts.append(", ".join(missing))
        index = getattr(block, "index", None)
        if index is not None and parts:
            by_block[index] = SEPARATOR.join(parts)
        if heading is not None:
            # A heading whose parser kept no level is taken as a sibling of the one before it (its level was settled
            # above, before the stack lost that sibling).
            stack.append((level, heading[1]))
    return by_block, by_group
