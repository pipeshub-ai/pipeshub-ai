"""The record query's candidate scan stops at its cap on ArangoDB. A seed over edges (a person, an organisation, a
link) can reach a record twice; removing those repeats with a COLLECT before the cap made the scan read the seed's
whole fan-out and run every filter first (COLLECT blocks), so a large seed timed out instead of answering capped.
Measured on ArangoDB 3.12 (50k records, two edges each to one person, LIMIT 100): COLLECT then LIMIT read 300k index
entries in 1.3 s; a traversal with uniqueVertices read 100k in 0.15 s."""
from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.record_query.engine import RESCAN_GROWTH
from app.modules.retrieval.record_query.pushdown import Pushdown
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

if TYPE_CHECKING:
    from app.services.graph_db.common.record_query_rows import RecordCandidates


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


def _store(held: int, read: list[int]) -> tuple[ArangoHTTPProvider, Neo4jProvider]:
    """Both providers over one store of ``held`` candidates that answers as the scan does: rows up to the bound
    ``scan_cap``, and ArangoDB's ``capped`` true once a scan reached that bound. ``read`` counts the rows handed out."""
    def rows(bound: int) -> list[dict[str, Any]]:
        out = [{"id": f"r{i}", "sort_ts": held - i} for i in range(min(held, bound))]
        read.append(len(out))
        return out

    async def aql(_query: str, bind_vars: dict[str, Any], **_kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{"keys": rows(bind_vars["scan_cap"]), "capped": held >= bind_vars["scan_cap"]}]

    async def cypher(_query: str, parameters: dict[str, Any], **_kw: Any) -> list[dict[str, Any]]:  # noqa: ANN401
        return [{"keys": [[r["id"], r["sort_ts"]] for r in rows(parameters["scan_cap"])]}]

    arango = _provider([])
    arango.execute_query = AsyncMock(side_effect=aql)
    neo4j = Neo4jProvider(logger=MagicMock(spec=logging.Logger), config_service=MagicMock())
    neo4j.client = MagicMock()
    neo4j.client.execute_query = AsyncMock(side_effect=cypher)
    return arango, neo4j


async def _until_not_capped(provider: ArangoHTTPProvider | Neo4jProvider, cap: int) -> RecordCandidates:
    # The engine's rule while it must decide every candidate (the holder probe): a capped scan is read again, bigger.
    while True:
        found = await provider.get_record_query_candidates("org", connector_ids=["c1"], pushdown=PEOPLE, scan_cap=cap)
        if not found.capped:
            return found
        cap *= RESCAN_GROWTH


@pytest.mark.parametrize("store", ["arango", "neo4j"])
@pytest.mark.parametrize("held", [1, 4, 16])
async def test_a_scope_that_fits_the_cap_is_scanned_once_and_each_candidate_read_once(store: str, held: int) -> None:
    read: list[int] = []
    provider = dict(zip(["arango", "neo4j"], _store(held, read), strict=True))[store]
    found = await _until_not_capped(provider, held)
    assert len(found.keys) == held
    assert len(read) == 1, read


@pytest.mark.parametrize("store", ["arango", "neo4j"])
async def test_a_scope_past_the_cap_says_it_was_capped_and_keeps_only_the_cap(store: str) -> None:
    provider = dict(zip(["arango", "neo4j"], _store(5, []), strict=True))[store]
    found = await provider.get_record_query_candidates("org", connector_ids=["c1"], pushdown=PEOPLE, scan_cap=4)
    assert found.capped
    assert [k.id for k in found.keys] == ["r0", "r1", "r2", "r3"]
