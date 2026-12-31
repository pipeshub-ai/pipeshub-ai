"""Paging a record query's matched rows with a keyset cursor.

A cursor names the last row of the previous page by its place in the sort
order (``"<sortTs>:<id>"`` for newest first), and nothing is held between
calls. The place is stable, the rows after it are not: each page reads the
current matches after that place, so a record added after it can take a row
on the next page and push the rest later, a record whose sort value changes
between calls moves to its new place and can be listed again or passed over,
and a scan stopped at its cap can read other candidates on a later call. It is opaque to the model: base64 of the key, tied to the
sort it was made for. A cursor is only a place in the order, never a record
the caller may see: a forged one starts the page somewhere else among rows
the access check already admitted.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import json
import math
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.modules.retrieval.record_query.evaluate import Row

NEWEST = "newest"
OLDEST = "oldest"
_MAX_CURSOR_CHARS = 512
INVALID_CURSOR = "cursor is not one this tool printed for this sort; copy it exactly or omit it"

SortKey = tuple[Any, ...]
ValueOf = Callable[[Any, str], Any]


def sort_key(row: Row, sort: str, value_of: ValueOf) -> SortKey:
    """The row's place in ``sort``: ``newest``, ``oldest``, or ``"<field> asc|desc"``.
    Ties go newest first, then by id; a row without the field comes after
    every row with it, either way, since unknown is neither high nor low."""
    newest = -int(row.get("sortTs") or 0)
    record_id = str(row.get("_key") or "")
    if sort == NEWEST:
        return newest, record_id
    if sort == OLDEST:
        return -newest, record_id
    name, direction = sort.split(" ")
    value = value_of(row, name)
    if value is None:
        return 1, 0, newest, record_id
    return 0, float(value) if direction == "asc" else -float(value), newest, record_id


def _key_types(sort: str) -> tuple[type, ...]:
    return (int, str) if sort in (NEWEST, OLDEST) else (int, float, int, str)


def encode_cursor(sort: str, key: SortKey) -> str:
    raw = json.dumps([sort, *key], separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(sort: str, cursor: str) -> SortKey:
    """The key ``cursor`` names; ValueError when it is not one made for ``sort``."""
    try:
        if len(cursor) > _MAX_CURSOR_CHARS:
            raise ValueError
        decoded = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError(INVALID_CURSOR) from exc
    types = _key_types(sort)
    if not isinstance(decoded, list) or len(decoded) != len(types) + 1 or decoded[0] != sort:
        raise ValueError(INVALID_CURSOR)
    key = tuple(decoded[1:])
    for value, kind in zip(key, types, strict=True):
        # An int of any size compares exactly; only a float can be infinite or NaN.
        ok = isinstance(value, str) if kind is str else (
            (isinstance(value, int) and not isinstance(value, bool))
            or (isinstance(value, float) and math.isfinite(value) and (kind is float or value.is_integer()))
        )
        if not ok:
            raise ValueError(INVALID_CURSOR)
    return key


def candidate_key(sort: str, sort_ts: int | None, record_id: str) -> SortKey | None:
    """A candidate's place in a time sort, from its scan key alone; None for a field sort, whose place needs the row."""
    if sort == NEWEST:
        return -int(sort_ts or 0), record_id
    if sort == OLDEST:
        return int(sort_ts or 0), record_id
    return None


def page(
    rows: list[Row], *, sort: str, cursor: str | None, limit: int, value_of: ValueOf,
    stop: SortKey | None = None, resume: SortKey | None = None,
) -> tuple[list[Row], int, str | None, bool]:
    """The page of ``rows`` after ``cursor``, where it starts among them, the
    cursor to continue with (None at the end), and whether the page stopped
    short of the end.

    ``stop`` is the place of the first candidate after ``cursor`` the scan did
    not decide: no row at or past it is shown, since one before it may be
    missing. A page cut there continues from the last row shown, or from
    ``resume`` (an admitted record's place, before ``stop``) when that is
    further; with neither it keeps ``cursor``, so a stopped page never ends
    the listing."""
    keyed = sorted(((sort_key(r, sort, value_of), r) for r in rows), key=lambda kr: kr[0])
    keys = [k for k, _ in keyed]
    start = bisect.bisect_right(keys, decode_cursor(sort, cursor)) if cursor else 0
    end = max(start, bisect.bisect_left(keys, stop)) if stop is not None else len(keyed)
    if limit <= 0:
        return [], start, None, False
    shown = keyed[start:min(start + limit, end)]
    if start + len(shown) < end:
        return [r for _, r in shown], start, encode_cursor(sort, shown[-1][0]), False
    if stop is None:
        return [r for _, r in shown], start, None, False
    places = [k for k in (shown[-1][0] if shown else None, resume) if k is not None]
    next_cursor = encode_cursor(sort, max(places)) if places else cursor
    return [r for _, r in shown], start, next_cursor, True


def in_order(rows: list[Row], *, sort: str, value_of: ValueOf, most: int) -> list[Row]:
    """The first ``most`` of ``rows`` as their pages show them, one page after the other."""
    return sorted(rows, key=lambda r: sort_key(r, sort, value_of))[:most]


__all__ = [
    "INVALID_CURSOR", "NEWEST", "OLDEST", "candidate_key", "decode_cursor", "encode_cursor", "in_order", "page", "sort_key",
]
