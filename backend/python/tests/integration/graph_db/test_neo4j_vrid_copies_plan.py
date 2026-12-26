"""Against a real Neo4j 5.26: ``get_vrid_copies`` seeks each virtual record id by its index, so its cost follows the
copies it reads, not the records of every org.

Two orgs of 40,000 records, two copies of each of 20,000 virtual record ids per org. The statement for 1,000 vrids
used to scan the whole ``virtualRecordId`` index once per vrid: 80,000,000 index rows and about 80M db hits for one
decide batch, growing with other orgs' data. A seek reads the 2,000 copies of the org (and the 2,000 of the other
org, which the org test drops), about 25k db hits. The statement's PROFILE pins that, on the first page and after a
cursor.
"""
from __future__ import annotations

import pytest
from neo4j import AsyncGraphDatabase

from tests.integration.graph_db.test_people_filter_real_backends import (
    NEO4J_PASSWORD,
    _open_neo4j,
)
from tests.support import it_backends

pytestmark = [pytest.mark.integration, pytest.mark.neo4j_only, pytest.mark.timeout(900)]

ORG, OTHER = "org-vcp-a", "org-vcp-b"
RECORDS_EACH = 40_000
VRIDS = 20_000
ASKED = 1_000
SEED_SLICE = 5_000
# The seek reads about 25 db hits per vrid; the scan read 80,000 per vrid.
MAX_DB_HITS = 100_000


def _hits(plan: dict) -> int:
    return int(plan.get("dbHits") or 0) + sum(_hits(c) for c in plan.get("children") or [])


def _operators(plan: dict) -> list[str]:
    return [str(plan.get("operatorType") or "")] + [op for c in plan.get("children") or [] for op in _operators(c)]


async def _profile(statement: str, parameters: dict) -> tuple[int, list[str], int]:
    driver = AsyncGraphDatabase.driver(it_backends.endpoint("NEO4J_IT_URI"), auth=("neo4j", NEO4J_PASSWORD))
    try:
        async with driver.session(database="neo4j") as session:
            result = await session.run("PROFILE " + statement, parameters)
            rows = [r async for r in result]
            summary = await result.consume()
    finally:
        await driver.close()
    return _hits(summary.profile), _operators(summary.profile), len(rows)


async def test_copies_are_sought_per_vrid_not_scanned(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = await _open_neo4j(monkeypatch)
    q = provider.client.execute_query
    try:
        await provider.ensure_schema()
        await q("MATCH (n:Record) WHERE n.orgId IN $o DETACH DELETE n", parameters={"o": [ORG, OTHER]})
        # One CREATE of 40,000 records is one transaction: with the 120 indexes on Record it holds more than the 200 MiB
        # `db.memory.transaction.max` the real-store stack sets, and Neo4j refuses it (#7203 on main). Seed in slices.
        for org, prefix in ((ORG, "ra"), (OTHER, "rb")):
            for start in range(0, RECORDS_EACH, SEED_SLICE):
                await q("""UNWIND range($start, $stop - 1) AS i
                        CREATE (:Record {id: $p + right('000000' + toString(i), 6), orgId: $org, connectorId: 'app-vcp',
                                         virtualRecordId: 'sv-' + right('000000' + toString(i % $v), 6),
                                         indexingStatus: 'COMPLETED', isDeleted: false, recordType: 'FILE'})""",
                        parameters={"start": start, "stop": min(start + SEED_SLICE, RECORDS_EACH), "org": org, "p": prefix,
                                    "v": VRIDS})
        await q("CALL db.awaitIndexes(300)")
        asked = sorted(f"sv-{i:06d}" for i in range(0, VRIDS, VRIDS // ASKED))

        captured: list[tuple[str, dict]] = []

        async def spy(query: str, parameters: dict | None = None, **kw: object) -> list[dict]:
            captured.append((query, dict(parameters or {})))
            return await q(query, parameters=parameters, **kw)

        monkeypatch.setattr(provider.client, "execute_query", spy)
        first = await provider.get_vrid_copies(ORG, asked, metadata_filters=None, time_range=None, after=None, limit=ASKED)
        cursor = (first[-1][1], first[-1][0])
        second = await provider.get_vrid_copies(ORG, asked, metadata_filters=None, time_range=None, after=cursor, limit=ASKED)
        monkeypatch.setattr(provider.client, "execute_query", q)

        assert len(first) == ASKED and all(r[0].startswith("ra") for r in first + second)
        assert {r[1] for r in first + second} <= set(asked)
        assert len(first) + len(second) == 2 * ASKED, "two copies of each asked vrid in the org, read over two pages"
        assert not {r[0] for r in first} & {r[0] for r in second}
        for label, (statement, parameters) in zip(("first page", "after a cursor"), captured, strict=True):
            hits, operators, rows = await _profile(statement, parameters)
            assert rows == ASKED, f"{label}: {rows} rows"
            assert not [op for op in operators if "Scan" in op], f"{label}: {operators}"
            assert hits <= MAX_DB_HITS, f"{label}: {hits} db hits for {ASKED} vrids (operators {operators})"
    finally:
        await q("MATCH (n:Record) WHERE n.orgId IN $o DETACH DELETE n", parameters={"o": [ORG, OTHER]})
        await provider.disconnect()
