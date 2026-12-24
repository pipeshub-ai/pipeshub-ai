"""The search access list of an app that opens every record (APP_LEVEL) on every read path, on PostgreSQL: the same worlds and reads as
``tests/permissions/test_app_level_search_every_path.py`` (Neo4j and ArangoDB), each equal to what ``check_access`` admits, so the three
stores give the same answer. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none."""
from __future__ import annotations

import pytest

from app.core.org_context import OrgContext, bind
from tests.permissions.graph import Graph, Namespace
from tests.permissions.test_app_level_search_every_path import (
    CATEGORY,
    CREATED,
    READS,
    findings,
    listed,
    walk_findings,
    worlds,
)

from .test_conformance import PgLayer, _hex

pytestmark = pytest.mark.integration


class _Dated(PgLayer):
    """Every record stored dated, so a time range keeps all of them."""

    def shape(self, graph: Graph) -> Graph:
        graph = super().shape(graph)
        return {**graph, "nodes": [{**n, "props": {**n["props"], "sourceCreatedAtTimestamp": CREATED, "sourceLastModifiedTimestamp": CREATED}}
                                   if n["kind"] == "Record" else n for n in graph["nodes"]]}


async def test_postgres_lists_what_the_access_check_admits_of_an_app_level_connector_on_every_path(pg_provider, pg_db) -> None:
    layer = _Dated(pg_provider, pg_db)
    ws = worlds()
    found: list[str] = []
    try:
        await layer.preload(list(ws.values()))
        for name, w in ws.items():
            prefix = layer._prefix[w]
            ns = Namespace(prefix)
            org = _hex(ns.org)
            records = [ns.id(n.id) for n in w.nodes if n.kind == "record"]
            with bind(OrgContext(org, None, "job", "job:test", "t")):
                await pg_provider.batch_upsert_nodes([{"id": ns.id("category"), "name": CATEGORY, "orgId": org}], "categories")
                await pg_provider.batch_create_edges([{"from_id": r, "from_collection": "records", "to_id": ns.id("category"),
                                                       "to_collection": "categories", "createdAtTimestamp": CREATED} for r in records],
                                                     "belongsToCategory")
            got = {read: await listed(pg_provider, ns, w, read, org=org) for read in READS}
            found += findings(name, w, prefix, got)
            found += await walk_findings(pg_provider, name, w, prefix, org=org)
        assert not found, "\n".join(found)
    finally:
        await layer.release(list(ws.values()))
