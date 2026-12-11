"""Where a table's header is when no model reads it: title rows above it, a header of two rows, or no header at all.

The plain table paths (no model) read Excel sheets and delimited files. Taking the first row with a value as the
header mislabels three common layouts, so these rules look at the first rows first:

* **Title rows.** Rows with a single value above a row with at least two are a caption ("Quarterly report"), not the
  header. They are kept as the table's caption.
* **Two header rows.** A header row with gaps (a merged "2024" over two columns) followed by a row of labels that fills
  them ("Budget", "Actual"), over data with numbers, is one header: "2024 Budget", "2024 Actual".
* **Key-value sheets.** Two columns of distinct short labels (not one pattern down a list) and values that are different
  facts, numbers and plain words ("Founded: 1999", "City: Pune"), have no header row: each row is its own label and value.

Every value still reaches the row text whichever rule fires; only the labels change.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

# Rows looked at to place the header; title rows are only ever this near the top.
SCAN_ROWS = 10
_MAX_TITLE_ROWS = 5
_KEY_VALUE_MIN_ROWS = 3
_KEY_VALUE_MAX_LABEL = 40
# A key-value table's rows are their own labels; its table names its two columns this way.
KEY_VALUE_COLUMNS = ["Label", "Value"]


@dataclass(frozen=True)
class PlainLayout:
    caption: str
    """The title rows' text, joined; empty when there are none."""
    header_start: int
    """Index of the first header row (rows above it are the caption or blank)."""
    header_rows: int
    """1 or 2; 0 for a key-value table, whose rows all hold data."""
    headers: list[str | None]
    """One name per column, before deduplication; None where the header has no name."""

    @property
    def data_start(self) -> int:
        return self.header_start + self.header_rows

    @property
    def key_value(self) -> bool:
        return self.header_rows == 0


def is_blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def is_number(value: object) -> bool:
    """A number, date or time, or text that reads as a number ("1,200", "12.5%")."""
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float, datetime, date, time)):
        return True
    if not isinstance(value, str):
        return False
    text = value.strip().replace(",", "").rstrip("%").lstrip("$€£₹-+")
    try:
        float(text)
    except ValueError:
        return False
    return bool(text)


_PLACEHOLDERS = frozenset({"n/a", "na", "-", "--", "—", "–", "?", "none", "null", "nil", "tbd", "tba", "unknown", "x"})


def _placeholder(value: object) -> bool:
    return isinstance(value, str) and value.strip().lower() in _PLACEHOLDERS


def _filled(row: Sequence[object]) -> list[int]:
    return [c for c, v in enumerate(row) if not is_blank(v)]


def plain_layout(rows: Sequence[Sequence[object]], width: int) -> PlainLayout:
    """The layout of a table whose first rows are ``rows`` (``width`` columns; blank rows included)."""
    rows = [list(r[:width]) + [None] * (width - len(r)) for r in rows[:SCAN_ROWS]]
    first = next((i for i, r in enumerate(rows) if _filled(r)), 0)
    default = PlainLayout("", first, 1, rows[first] if rows else [None] * width)
    if width < 2 or not rows:
        return default

    start, titles = first, []
    while (
        start < len(rows) and len(titles) < _MAX_TITLE_ROWS
        and len(_filled(rows[start])) <= 1
    ):
        if _filled(rows[start]):
            titles.append(str(rows[start][_filled(rows[start])[0]]).strip())
        start += 1
    # Title rows count only above a row that reads as a header (two or more values, mostly text) over data with a
    # number in it: a one-label header over a table of numbers, or a text-only table, keeps the first row as header.
    if titles and not _header_over_numbers(rows, start):
        return default
    caption = ". ".join(titles)

    if start >= len(rows):
        return default  # the sample is all blank or titles: nothing here reads as a header
    if not titles:
        key_value = _key_value(rows[start:], start)
        if key_value is not None:
            return key_value

    header = rows[start]
    if start + 2 < len(rows) and _second_header_row(header, rows[start + 1], rows[start + 2]):
        sub = rows[start + 1]
        names: list[str | None] = []
        carried: object = None
        for c in range(width):
            if not is_blank(header[c]):
                carried = header[c]
            top = header[c] if not is_blank(header[c]) else carried
            parts = [str(p).strip() for p in (top, sub[c]) if not is_blank(p)]
            names.append(" ".join(parts) or None)
        return PlainLayout(caption, start, 2, names)
    return PlainLayout(caption, start, 1, header)


def _header_over_numbers(rows: list[list[object]], start: int) -> bool:
    if start >= len(rows) - 1:
        return False
    labels = _filled(rows[start])
    if len(labels) < 2 or 2 * sum(is_number(rows[start][c]) for c in labels) > len(labels):
        return False
    return any(is_number(v) for row in rows[start + 1:] for v in row)


def first_row_layout(rows: Sequence[Sequence[object]], width: int) -> PlainLayout:
    """The layout read with no rules: the first row with a value is the header (cloud, and before these rules)."""
    rows = [list(r[:width]) + [None] * (width - len(r)) for r in rows[:SCAN_ROWS]]
    first = next((i for i, r in enumerate(rows) if _filled(r)), 0)
    return PlainLayout("", first, 1, rows[first] if rows else [None] * width)


def _second_header_row(header: list[object], sub: list[object], data: list[object]) -> bool:
    filled = _filled(header)
    gaps = [c for c in range(filled[0] + 1, len(header)) if is_blank(header[c])] if filled else []
    if not gaps or any(is_blank(sub[c]) for c in gaps):
        return False
    # A second header row leaves a blank under a label that spans both rows (a merged "Department"); a first data row
    # of text fills every column.
    if not any(is_blank(sub[c]) for c in filled):
        return False
    labels = _filled(sub)
    return (
        not any(is_number(sub[c]) for c in labels)
        and any(is_number(data[c]) for c in labels)
    )


def _pattern(label: str) -> str:
    return re.sub(r"\d+", "#", label.strip().lower())


def _key_value(rows: list[list[object]], start: int) -> PlainLayout | None:
    rows = [r for r in rows if _filled(r)]
    # exactly two columns, a label and a value in each row
    if len(rows) < _KEY_VALUE_MIN_ROWS or any(len(r) != 2 or _filled(r) != [0, 1] for r in rows):
        return None
    labels = [r[0] for r in rows]
    if not all(isinstance(v, str) and not is_number(v) for v in labels) or len(set(labels)) != len(labels):
        return None
    # The labels are field names: short, and not one pattern repeated down a list ("Person 1", "Person 2").
    if any(len(v.strip()) > _KEY_VALUE_MAX_LABEL for v in labels) or len({_pattern(v) for v in labels}) * 4 < len(labels) * 3:
        return None
    # Under a real header the second column holds one kind of value, maybe with placeholders ("N/A"), a stray value
    # of another kind, or one kind written several ways ("+91 98…", "ext 77", 4521). A key-value sheet holds different
    # facts: numbers and plain words ("Founded: 1999", "City: Pune"). Each needs a quarter of the values.
    values = [r[1] for r in rows[1:] if not _placeholder(r[1])]
    numbers = sum(is_number(v) for v in values)
    words = sum(isinstance(v, str) and not any(ch.isdigit() for ch in v) for v in values)
    if not values or min(numbers, words) * 4 < len(values):
        return None
    return PlainLayout("", start, 0, [None, None])


# The rows of one table a Private AI mode indexes: the Excel model path's cap (the same setting), so a sheet of
# hundreds of thousands of rows neither takes hours to embed on a CPU nor outgrows what storage takes for one record.
ROW_CAP_ENV = "EXCEL_MAX_TABLE_ROWS_TO_INDEX"
ROW_CAP_KEY = "row_cap"
_ROW_CAP_NOTE_START = "Indexed the first "


def table_row_cap() -> int:
    from app.utils.env_config import env_positive_int

    return env_positive_int(ROW_CAP_ENV, 20000)


def row_cap_lead(indexed: int, total: int) -> str:
    """The sentence a capped table's summary starts with."""
    return f"{_ROW_CAP_NOTE_START}{indexed:,} of {total:,} rows."


def table_summary_lead(caption: str, indexed: int, total: int) -> str:
    """What a table's summary starts with: its caption, and the row cap when it cut the table; empty for neither."""
    parts = [f"{caption}." if caption else "", row_cap_lead(indexed, total) if total > indexed else ""]
    return " ".join(p for p in parts if p)


def row_cap_note(groups: Sequence[object]) -> str | None:
    """The record's note for the tables the cap cut (``ROW_CAP_KEY`` in a table group's data), or None."""
    cut = [g.data[ROW_CAP_KEY] for g in groups if isinstance(getattr(g, "data", None), dict) and ROW_CAP_KEY in g.data]
    if not cut:
        return None
    where = [f"{c['indexed']:,} of {c['total']:,} rows" + (f" in {c['where']}" if c.get("where") else "") for c in cut]
    return f"{_ROW_CAP_NOTE_START}{'; '.join(where)}. Split the file into smaller files to index the rest."


def is_row_cap_note(note: object) -> bool:
    return isinstance(note, str) and note.startswith(_ROW_CAP_NOTE_START)
