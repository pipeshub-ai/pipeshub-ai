"""Which record to cite when several records a reader may open carry the same content (one ``virtualRecordId``).

The rule is one: the record to cite is the smallest accessible record id, compared by code point (Python ``<``), whatever grant,
connector, Collection or order of reading reached it. Readers with the same access are then given the same record.

Used by ``IGraphDBProvider.check_access``, the Neo4j and ArangoDB accessible-records maps (and their merges across connectors and
Collections) and the timeline read (``dated_scope``). The PostgreSQL provider does not call these functions: it sorts its candidate
records by id in Python (``sorted(..., key=id)`` in ``postgres/permissions.py``, the same code-point order) and keeps the first of each
virtual id, which is the same rule. A store's own ordering (a locale-aware collation, a traversal order) is never what decides.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, MutableMapping


def keep_smallest(chosen: MutableMapping[str, str], virtual_id: str, record_id: str) -> None:
    """Record ``record_id`` for ``virtual_id`` unless a smaller one is already chosen."""
    if virtual_id not in chosen or record_id < chosen[virtual_id]:
        chosen[virtual_id] = record_id


def smallest_per_virtual_id(pairs: Iterable[tuple[str | None, str | None]]) -> dict[str, str]:
    """``virtualRecordId -> recordId`` over ``(virtualRecordId, recordId)`` pairs, the smallest record id winning; a pair with either empty is skipped."""
    chosen: dict[str, str] = {}
    for virtual_id, record_id in pairs:
        if virtual_id and record_id:
            keep_smallest(chosen, virtual_id, record_id)
    return chosen


def merge_smallest(into: MutableMapping[str, str], other: Mapping[str, str]) -> None:
    """Fold the map ``other`` into ``into``: for each virtual id the smaller record id wins, whichever map it came from."""
    for virtual_id, record_id in other.items():
        keep_smallest(into, virtual_id, record_id)
