"""A world of waiting records on each graph store, for the tests of the keyset reads of the recovery pass.

``world`` seeds records straight into the store (a minimal document each of the three stores accepts: Neo4j and
ArangoDB through their own client, PostgreSQL through ``batch_upsert_nodes`` with schema enforcement off), so a test
can build 100,000 of them. Every record of a run carries the run's own organisation, which ``remove`` deletes.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames
from app.core.org_context import for_org
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

RECORDS = CollectionNames.RECORDS.value
APPS = CollectionNames.APPS.value
ARANGO_DB = "waiting_pages_it"
logger = logging.getLogger("waiting-pages-it")


def record_doc(key: str, org: str, connector: str, status: str, **extra: Any) -> dict[str, Any]:  # noqa: ANN401
    """The fields every store's record schema requires, and no others."""
    return {
        "id": key, "orgId": org, "connectorId": connector, "indexingStatus": status, "recordName": f"name-{key}",
        "externalRecordId": f"ext-{key}", "recordType": "FILE", "origin": "CONNECTOR", "createdAtTimestamp": 1, **extra,
    }


@dataclass
class World:
    store: str
    provider: IGraphDBProvider
    run: str
    org: str
    other_org: str
    created: list[str] = field(default_factory=list)

    def key(self, name: str | int) -> str:
        return f"{name}-{self.run}"

    def connector(self, name: str) -> str:
        return f"{name}-{self.run}"

    async def seed(self, docs: list[dict[str, Any]]) -> None:
        """Insert records (``record_doc`` shapes, ``id`` the key) in batches of 5,000: each batch is one transaction, and with the
        indexes on Record one of 20,000 holds more than the 200 MiB ``db.memory.transaction.max`` of the real-store stack."""
        for start in range(0, len(docs), 5_000):
            await self._insert(docs[start:start + 5_000])
        self.created += [d["id"] for d in docs]

    async def _insert(self, docs: list[dict[str, Any]]) -> None:
        p = self.provider
        if self.store == "neo4j":
            assert isinstance(p, Neo4jProvider)
            await p.client.execute_query("UNWIND $rows AS r CREATE (n:Record) SET n = r", parameters={"rows": docs})
        elif self.store == "arango":
            await p.http_client.execute_aql(
                "FOR r IN @rows INSERT r INTO @@c",
                {"rows": [{**{k: v for k, v in d.items() if k != "id"}, "_key": d["id"]} for d in docs], "@c": RECORDS},
            )
        else:
            for org in dict.fromkeys(d["orgId"] for d in docs):
                with for_org(org, job="test"):
                    assert await p.batch_upsert_nodes([{**d, "_key": d["id"]} for d in docs if d["orgId"] == org], RECORDS)

    async def waiting_marked(self, key: str) -> bool | None:
        """Whether the record carries the marker the sweep's due index is keyed on: the label ``RecordWaiting`` on Neo4j, the flag ``waitingMarker`` (true) on
        ArangoDB. PostgreSQL has no marker (its partial index is defined by the status itself): None."""
        p = self.provider
        if self.store == "neo4j":
            rows = await p.client.execute_query("MATCH (n:Record:RecordWaiting {id: $k}) RETURN count(n) AS c", parameters={"k": key})
            return bool(rows[0]["c"])
        if self.store == "arango":
            rows = await p.http_client.execute_aql("RETURN DOCUMENT(@@c, @k).waitingMarker", {"@c": RECORDS, "k": key})
            return rows[0] is True
        return None

    async def set_status(self, org: str, keys: list[str], status: str, **fields: Any) -> None:  # noqa: ANN401
        """Move records to ``status`` (the write a consumer or a connector makes)."""
        patch = {"indexingStatus": status, **fields}
        p = self.provider
        if self.store == "neo4j":
            await p.client.execute_query("MATCH (n:Record) WHERE n.id IN $ids SET n += $patch", parameters={"ids": keys, "patch": patch})
        elif self.store == "arango":
            await p.http_client.execute_aql("FOR r IN @@c FILTER r._key IN @ids UPDATE r WITH @patch IN @@c", {"@c": RECORDS, "ids": keys, "patch": patch})
        else:
            with for_org(org, job="test"):
                assert await p.batch_update_nodes([{"id": k, **patch} for k in keys], RECORDS)

    async def page(self, org: str, connector: str, status: str, after: str | None, limit: int) -> list[dict[str, Any]]:
        with for_org(org, job="test"):
            return await self.provider.get_waiting_record_page(org, connector, status, after, limit)

    async def walk(self, org: str, connector: str, status: str, limit: int, *, between: Any = None) -> list[str]:  # noqa: ANN401
        """The keys of a whole walk, ``limit`` at a time; ``between(page_number, keys_so_far)`` runs after each page."""
        keys: list[str] = []
        after: str | None = None
        n = 0
        while True:
            page = await self.page(org, connector, status, after, limit)
            keys += [d["_key"] for d in page]
            n += 1
            if between is not None:
                await between(n, keys)
            if getattr(page, "rows_read", len(page)) < limit:        # rows of another org are read and not returned: the page is the last by what was read
                return keys
            after = getattr(page, "last_key", None) or page[-1]["_key"]


def world_fixture(stores: tuple[str, ...]):  # noqa: ANN201 - a pytest fixture
    """The ``world`` fixture for the given stores. A test file takes the stores its CI job runs, so that a case id names exactly the stores of its job:
    backend-matrix selects by ``-k neo4j`` / ``-k arango`` and fails on a skip, pg-runtime runs the PostgreSQL twin in tests/integration/graph_db/postgres/."""

    @pytest.fixture(params=list(stores))
    async def world(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
        async for w in _world(request.param, monkeypatch):
            yield w

    return world


# The graph jobs of backend-matrix run these on the two stores they start; the PostgreSQL cases are the twin file's (pg-runtime).
world = world_fixture(("neo4j", "arango"))


async def _world(store: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    async with contextlib.AsyncExitStack() as cleanup:
        if store == "postgres":
            if not os.environ.get("PG_CORE_URL"):
                if os.environ.get("CI"):
                    pytest.fail("PG_CORE_URL is not set, but this job runs the PostgreSQL graph tests: a skip here would be a silent hole")
                pytest.skip("PG_CORE_URL is not set")
            monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
            from app.core.db import DbConfig, KernelDB
            from app.services.graph_db.postgres.provider import PostgresGraphProvider

            db = KernelDB(DbConfig.from_env("connectors"))
            await db.start()
            cleanup.push_async_callback(db.close)
            provider: IGraphDBProvider = PostgresGraphProvider(logger, db)
        else:
            try:
                provider = await (connect_neo4j(logger, monkeypatch) if store == "neo4j" else connect_arango(logger, ARANGO_DB))
            except Exception as exc:
                backend_unavailable(store, exc)
            if (disconnect := getattr(provider, "disconnect", None)) is not None:
                cleanup.push_async_callback(disconnect)
        run = uuid.uuid4().hex[:10]
        w = World(store, provider, run, ("a" + run).rjust(24, "0"), ("b" + run).rjust(24, "0"))  # an org id is 24 hex digits

        async def remove() -> None:
            with contextlib.suppress(Exception):
                for org in (w.org, w.other_org):
                    # In slices: a world of 400,000 records removed in one statement is itself more than the store's transaction allows.
                    if w.store == "neo4j":
                        while await provider.client.execute_query(
                                "MATCH (n:Record {orgId: $o}) WITH n LIMIT 10000 DETACH DELETE n RETURN count(*) AS c", parameters={"o": org}, plain=True) != [{"c": 0}]:
                            pass
                    elif w.store == "arango":
                        while await provider.http_client.execute_aql(
                                "FOR r IN @@c FILTER r.orgId == @o LIMIT 20000 REMOVE r IN @@c COLLECT WITH COUNT INTO n RETURN n", {"@c": RECORDS, "o": org}) != [0]:
                            pass
                    else:
                        with for_org(org, job="test"):
                            await provider._q(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE coll = 'records'"), None, write=True)

        cleanup.push_async_callback(remove)
        yield w


def json_default(value: object) -> str:
    return json.dumps(value, sort_keys=True)


async def analyze_as_owner(world: World, *, leaves_autovacuum: bool | None = None) -> None:
    """``ANALYZE graph.nodes`` as the table's owner (PG_ADMIN_URL): the connectors login's ANALYZE is refused with a warning and changes nothing, so a test that sets
    the statistics through it measures whatever autovacuum left. Asserts that some leaf was analyzed by the call. ``leaves_autovacuum`` False/True turns autovacuum
    off/on for the leaves (reloption), so the statistics stay as set until the test says otherwise."""
    import asyncpg

    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        message = "PG_ADMIN_URL (a login that owns graph.nodes) is needed to set the statistics of the table"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    con = await asyncpg.connect(url.replace("postgresql+psycopg://", "postgresql://"))
    try:
        leaves = [r["relname"] for r in await con.fetch(
            "SELECT c.relname FROM pg_partition_tree('graph.nodes') t JOIN pg_class c ON c.oid = t.relid WHERE t.isleaf")]
        if leaves_autovacuum is not None:
            for leaf in leaves:
                await con.execute(f"ALTER TABLE graph.{leaf} SET (autovacuum_enabled = {'true' if leaves_autovacuum else 'false'})")
        before = await con.fetchval("SELECT coalesce(extract(epoch from max(last_analyze)), 0)::float8 FROM pg_stat_user_tables WHERE schemaname = 'graph' AND relname = ANY($1)", leaves)
        await con.execute("ANALYZE graph.nodes")
        for _ in range(50):                       # the statistics collector reports it a moment later
            after = await con.fetchval("SELECT coalesce(extract(epoch from max(last_analyze)), 0)::float8 FROM pg_stat_user_tables WHERE schemaname = 'graph' AND relname = ANY($1)", leaves)
            if after > before:
                return
            await asyncio.sleep(0.2)
        raise AssertionError("ANALYZE graph.nodes as the owner did not analyze any leaf")
    finally:
        await con.close()


@contextlib.asynccontextmanager
async def leaves_autovacuum_off(world: World) -> AsyncIterator[None]:
    """``analyze_as_owner(world, leaves_autovacuum=False)`` for the length of the ``async with``: the leaves get autovacuum back on the way out, however it is left
    (a failed ALTER or ANALYZE inside the call too, so a later test of the same database never inherits the override)."""
    try:
        await analyze_as_owner(world, leaves_autovacuum=False)
        yield
    finally:
        await restore_autovacuum(world)


async def restore_autovacuum(world: World) -> None:
    """Autovacuum back on for the leaves of graph.nodes (``analyze_as_owner(..., leaves_autovacuum=False)`` turned it off)."""
    import asyncpg

    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        return
    con = await asyncpg.connect(url.replace("postgresql+psycopg://", "postgresql://"))
    try:
        for r in await con.fetch(
            "SELECT c.relname FROM pg_partition_tree('graph.nodes') t JOIN pg_class c ON c.oid = t.relid WHERE t.isleaf"):
            await con.execute(f"ALTER TABLE graph.{r['relname']} RESET (autovacuum_enabled)")
    finally:
        await con.close()


async def make_statistics_stale(world: World) -> None:
    """Leave the statistics of the leaves of graph.nodes as a table that was nearly empty when it was last analyzed has them (a tuple, a page, no column statistics),
    whatever autovacuum did meanwhile: what a bulk load leaves until the next analyze. Needs a superuser (PG_ADMIN_URL)."""
    import asyncpg

    url = os.environ.get("PG_ADMIN_URL")
    if not url:
        message = "PG_ADMIN_URL (a superuser) is needed to set the statistics of the table"
        if os.environ.get("CI"):
            pytest.fail(message)
        pytest.skip(message)
    con = await asyncpg.connect(url.replace("postgresql+psycopg://", "postgresql://"))
    try:
        await con.execute(
            "DELETE FROM pg_statistic WHERE starelid IN (SELECT relid FROM pg_partition_tree('graph.nodes') WHERE isleaf)")
        await con.execute(
            "UPDATE pg_class SET reltuples = 1, relpages = 1 WHERE oid IN (SELECT relid FROM pg_partition_tree('graph.nodes') WHERE isleaf)")
        stale = await con.fetchval(
            "SELECT count(*) FROM pg_class WHERE oid IN (SELECT relid FROM pg_partition_tree('graph.nodes') WHERE isleaf) AND reltuples <> 1")
        assert stale == 0, "the statistics of some leaf could not be made stale"
    finally:
        await con.close()
