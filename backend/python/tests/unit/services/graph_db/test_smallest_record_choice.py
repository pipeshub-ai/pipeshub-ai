"""Content that several accessible records share maps to the smallest record id, whatever order the rows arrive in."""

from __future__ import annotations

import itertools
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.dated_scope import DatedRow, virtual_ids_in_range
from app.services.graph_db.neo4j.neo4j_provider import _virtual_id_map

PAIRS = [["vr-1", "r3"], ["vr-1", "r1"], ["vr-1", "r2"], ["vr-2", "r9"], ["vr-2", "r8"]]
EXPECTED = {"vr-1": "r1", "vr-2": "r8"}


def test_the_neo4j_map_keeps_the_smallest_record_id_in_any_row_order() -> None:
    for order in itertools.permutations(PAIRS):
        assert _virtual_id_map([{"pairs": list(order)}]) == EXPECTED


def test_a_timeline_read_keeps_the_smallest_admitted_record_id_in_any_row_order() -> None:
    rows = [DatedRow(v, r, created=10) for v, r in PAIRS] + [DatedRow("vr-1", "r0", created=1)]
    # r0 is outside the range, so it is not admitted and r1 is the smallest that is.
    admitted = virtual_ids_in_range(list(reversed(rows)), {"source_created_after_ms": 5})
    assert admitted == EXPECTED


class _PassThroughCache:
    enabled = True

    async def get_or_compute_kb(self, org_id: str, kb_id: str, load) -> dict[str, str]:
        return await load()


@pytest.mark.parametrize("order", [["kb-a", "kb-b"], ["kb-b", "kb-a"], None])
async def test_the_cached_collection_read_keeps_the_smallest_record_id_in_any_collection_order(order: list[str] | None) -> None:
    """The cached read (the default when the accessible-records cache is on) agrees with the uncached one for a file held by two Collections."""
    import logging

    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    provider = Neo4jProvider(logging.getLogger("smallest-record"), MagicMock())
    provider.accessible_records_cache = _PassThroughCache()
    provider._get_accessible_kb_ids = AsyncMock(return_value=["kb-a", "kb-b"])
    maps = {"kb-a": {"vr-dup": "rec-9", "vr-2": "rec-1"}, "kb-b": {"vr-dup": "rec-1", "vr-2": "rec-9"}}
    provider._get_kb_virtual_ids_for_kb = AsyncMock(side_effect=lambda kb: maps[kb])

    assert await provider._get_kb_virtual_ids_cached("u", "org", order) == {"vr-dup": "rec-1", "vr-2": "rec-1"}


def test_the_arango_map_takes_the_smallest_record_id_by_code_point() -> None:
    """Mixed-case and non-UUID keys: "Zeta" < "alpha" by code point (as check_access and the merge compare); a locale-aware collation says the opposite."""
    from app.services.graph_db.arango.arango_http_provider import (
        _smallest_record_per_virtual_id,
    )

    rows = [
        {"virtualRecordId": "v1", "recordId": "alpha"}, {"virtualRecordId": "v1", "recordId": "Zeta"},
        {"virtualRecordId": "v2", "recordId": "beta-2"}, {"virtualRecordId": "v2", "recordId": "Beta-1"}, {"virtualRecordId": "v2", "recordId": None},
        {"virtualRecordId": None, "recordId": "x"}, None,
    ]

    for order in (rows, list(reversed(rows))):
        assert _smallest_record_per_virtual_id(order) == {"v1": "Zeta", "v2": "Beta-1"}


def test_the_shared_helper_applies_the_one_rule_in_any_order() -> None:
    from app.services.graph_db.record_choice import (
        keep_smallest,
        merge_smallest,
        smallest_per_virtual_id,
    )

    pairs = [("v1", "Zeta"), ("v1", "alpha"), ("v2", "r2"), ("v2", "r1"), ("v3", None), (None, "x"), ("", "y")]
    for order in (pairs, list(reversed(pairs))):
        assert smallest_per_virtual_id(order) == {"v1": "Zeta", "v2": "r1"}  # by code point: uppercase before lowercase

    into = {"v1": "r5", "v2": "r1"}
    merge_smallest(into, {"v1": "r3", "v2": "r9", "v4": "r7"})
    assert into == {"v1": "r3", "v2": "r1", "v4": "r7"}

    chosen: dict[str, str] = {}
    for record_id in ("b", "a", "c"):
        keep_smallest(chosen, "v", record_id)
    assert chosen == {"v": "a"}
