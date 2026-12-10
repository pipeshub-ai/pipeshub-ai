"""The sweep of records stranded on inactive connectors, on the real graph stores: what it moves, and what it reads to find out.

It used to page every QUEUED and IN_PROGRESS record of the org by offset (a sort of the whole status per page), to find the rows of inactive connectors,
which usually are none: ~66 M record reads per pass at 80,000 QUEUED records. Now the connectors are read first and an inactive one's rows are walked by key.

Runs in backend-matrix on both graph jobs (NEO4J_IT_URI, ARANGO_IT_URL). PostgreSQL: postgres/test_codegraph.py runs the sweep under row-level security.
"""
from __future__ import annotations

from typing import Any

import pytest

from app.config.constants.arangodb import CollectionNames, ProgressStatus
from app.config.constants.neo4j import collection_to_label
from app.core.org_context import for_org
from app.indexing_main import _sweep_queued_records_for_inactive_connectors
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db.test_waiting_record_pages_real_backends import (
    neo4j_profile,
)
from tests.integration.graph_db.waiting_pages_support import (  # noqa: F401  (world is a fixture)
    RECORDS,
    World,
    logger,
    record_doc,
    world,
    world_fixture,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

neo4j_world = world_fixture(("neo4j",))      # a case of one store has that store's fixture alone: backend-matrix fails on a skip
APPS = CollectionNames.APPS.value
QUEUED = ProgressStatus.QUEUED.value
IN_PROGRESS = ProgressStatus.IN_PROGRESS.value
OFF = ProgressStatus.AUTO_INDEX_OFF.value


async def app(w: World, name: str, *, active: bool, org: str | None = None) -> str:
    key = w.connector(name)
    await w.provider.batch_upsert_nodes([{"_key": key, "orgId": org or w.org, "name": name, "type": "SLACK", "appGroup": "Slack", "scope": "team", "isActive": active, "createdAtTimestamp": 1}], APPS)
    w.created_apps = [*getattr(w, "created_apps", []), key]
    return key


async def drop_apps(w: World) -> None:
    keys = getattr(w, "created_apps", [])
    if w.store == "neo4j":
        await w.provider.client.execute_query(f"MATCH (n:{collection_to_label(APPS)}) WHERE n.id IN $ids DETACH DELETE n", parameters={"ids": keys})
    else:
        await w.provider.http_client.execute_aql("FOR d IN @@c FILTER d._key IN @ids REMOVE d IN @@c", {"@c": APPS, "ids": keys})


class RecordReads:
    """What the sweep asks the store of the records: every statement on the Record label (Neo4j) or call of the paged read (both)."""

    def __init__(self, w: World) -> None:
        self.w, self.calls, self.statements, self.hits, self.ops = w, [], [], 0, set()
        provider = w.provider
        self._paged = provider.get_documents_paginated

        async def paged(collection: str, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            if collection == RECORDS:
                self.calls.append(kwargs)
            return await self._paged(collection, *args, **kwargs)

        provider.get_documents_paginated = paged
        if isinstance(provider, Neo4jProvider):
            self._execute = provider.client.execute_query

            async def execute(query: str, parameters: dict[str, Any] | None = None, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
                if "MATCH (r:Record)" in query:      # the QUEUED walk: the waiting-record page
                    # Profiled where it is asked, before the sweep moves the rows it has just read: the cost of the page as the page was.
                    hits, names = await neo4j_profile(w, query, **(parameters or {}))
                    self.statements.append((query, dict(parameters or {})))
                    self.hits += hits
                    self.ops.update(names)
                return await self._execute(query, parameters, *args, **kwargs)

            provider.client.execute_query = execute

    def restore(self) -> None:
        self.w.provider.get_documents_paginated = self._paged
        if isinstance(self.w.provider, Neo4jProvider):
            self.w.provider.client.execute_query = self._execute


async def run_sweep(w: World, page_size: int = 100) -> tuple[int, RecordReads]:
    reads = RecordReads(w)
    try:
        with for_org(w.org, job="test.queued_sweep"):
            swept = await _sweep_queued_records_for_inactive_connectors(graph_provider=w.provider, logger=logger, page_size=page_size, org_id=w.org)
    finally:
        reads.restore()
    return swept, reads


async def status_of(w: World, key: str) -> str:
    with for_org(w.org, job="test"):
        return (await w.provider.get_document(key, RECORDS))["indexingStatus"]


async def test_it_moves_the_rows_of_an_inactive_connector_and_only_those(world: World) -> None:  # noqa: F811
    w = world
    try:
        dead, live = await app(w, "dead", active=False), await app(w, "live", active=True)
        other_dead = await app(w, "other-dead", active=False, org=w.other_org)
        docs = [record_doc(w.key(f"dq{i:03d}"), w.org, dead, QUEUED) for i in range(250)]
        docs += [record_doc(w.key(f"dp{i:03d}"), w.org, dead, IN_PROGRESS, processingStartedAt=1) for i in range(30)]
        docs += [record_doc(w.key(f"lq{i:03d}"), w.org, live, QUEUED) for i in range(120)]
        docs += [record_doc(w.key(f"oq{i:03d}"), w.other_org, other_dead, QUEUED) for i in range(10)]
        await w.seed(docs)
        swept, _ = await run_sweep(w, page_size=100)
        assert swept == 280
        assert {await status_of(w, w.key(f"dq{i:03d}")) for i in (0, 99, 100, 249)} == {OFF}
        assert {await status_of(w, w.key(f"dp{i:03d}")) for i in (0, 29)} == {OFF}
        assert {await status_of(w, w.key(f"lq{i:03d}")) for i in (0, 119)} == {QUEUED}
        with for_org(w.other_org, job="test"):
            assert (await w.provider.get_document(w.key("oq000"), RECORDS))["indexingStatus"] == QUEUED, "another org's connector is not this org's to sweep"
    finally:
        await drop_apps(w)


async def test_with_no_inactive_connector_the_sweep_reads_no_record_whatever_waits(world: World) -> None:  # noqa: F811
    w = world
    try:
        live = await app(w, "live", active=True)
        await w.seed([record_doc(w.key(f"q{i}"), w.org, live, QUEUED) for i in range(5000)])
        swept, reads = await run_sweep(w)
        assert swept == 0
        assert reads.calls == [] and reads.statements == [], "the live connector's backlog was read"
    finally:
        await drop_apps(w)


async def test_the_neo4j_walk_of_an_inactive_connector_costs_its_own_pages_not_the_backlog_of_the_live_ones(neo4j_world: World) -> None:
    w = neo4j_world
    try:
        dead, live = await app(w, "dead", active=False), await app(w, "live", active=True)
        await w.seed([record_doc(w.key(f"d{i:03d}"), w.org, dead, QUEUED) for i in range(100)])
        await w.seed([record_doc(w.key(f"s{i:05d}"), w.org, live, QUEUED) for i in range(300)])
        _, small = await run_sweep(w)
        await w.seed([record_doc(w.key(f"t{i:05d}"), w.org, live, QUEUED) for i in range(30_000)])
        await w.seed([record_doc(w.key(f"e{i:03d}"), w.org, dead, QUEUED) for i in range(100)])
        _, large = await run_sweep(w)
        assert small.statements and large.statements
        bad = {"Sort", "Top", "PartialTop", "NodeByLabelScan", "AllNodesScan"} & (small.ops | large.ops)
        assert not bad, f"the walk is not a seek of (connector, status, key): {bad}"
        # 100 + 100 rows of the dead connector over the same number of pages as before: the 30,000 rows of the live one are not read.
        assert large.hits < 3 * small.hits + 500, (small.hits, large.hits)
        # The premise: the page this replaces (the whole status of the org, sorted, per page) reads every waiting record of the org, live ones included.
        old_page, _ = await neo4j_profile(
            w, "MATCH (n:Record) WHERE n.indexingStatus = $s AND n.orgId = $o ORDER BY n.id SKIP 0 LIMIT 100 RETURN n", s=QUEUED, o=w.org)
        assert old_page > 20 * large.hits / 2, (old_page, large.hits)
    finally:
        await drop_apps(w)
