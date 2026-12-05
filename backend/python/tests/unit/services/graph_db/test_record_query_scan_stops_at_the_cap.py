"""The record query's candidate scan stops at its cap on ArangoDB. A seed over edges (a person, an organisation, a
link) can reach a record twice; removing those repeats with a COLLECT before the cap made the scan read the seed's
whole fan-out and run every filter first (COLLECT blocks), so a large seed timed out instead of answering capped.
Measured on ArangoDB 3.12 (50k records, two edges each to one person, LIMIT 100): COLLECT then LIMIT read 300k index
entries in 1.3 s; a traversal with uniqueVertices read 100k in 0.15 s."""
from __future__ import annotations

import logging
import re
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider


def _provider(rows: list) -> ArangoHTTPProvider:
    p = ArangoHTTPProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    p.execute_query = AsyncMock(return_value=rows)
    return p


PEOPLE = Pushdown(people=[{"ids": ["u1"], "edges": ["ASSIGNED_TO"]}])
ORGS = Pushdown(organizations=[["o1"]])
LINKS = Pushdown(links=[{"ids": ["r1"], "relation": None}])


@pytest.mark.parametrize("pushed", [PEOPLE, ORGS, LINKS], ids=["people", "organizations", "links"])
async def test_an_edge_seed_skips_repeats_as_it_walks_and_nothing_blocking_comes_before_the_cap(pushed: Pushdown) -> None:
    p = _provider([{"keys": [], "capped": False}])
    await p.get_record_query_candidates("org", connector_ids=["c1"], pushdown=pushed, scan_cap=10)
    query = p.execute_query.await_args.args[0]
    scan = query[query.index("LET scan_0"):query.index("LET keys")]
    assert 'uniqueVertices: "global"' in scan
    assert not re.search(r"\b(COLLECT|SORT)\s", scan), "a blocking step before the cap reads the whole seed"
    assert re.search(r"LIMIT @scan_cap\s+RETURN", scan)


async def test_repeats_left_after_the_cap_are_removed_and_a_full_scan_says_it_was_capped() -> None:
    p = _provider([{"keys": [{"id": "r2", "sort_ts": 5}, {"id": "r1", "sort_ts": 9}], "capped": True}])
    found = await p.get_record_query_candidates("org", connector_ids=["c1"], pushdown=PEOPLE, scan_cap=10)
    assert [k.id for k in found.keys] == ["r2", "r1"] and found.capped
    query = p.execute_query.await_args.args[0]
    assert "COLLECT id = k.id, sort_ts = k.sort_ts" in query[query.index("LET keys"):]
