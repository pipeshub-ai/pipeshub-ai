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
    collection_walk_findings,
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


async def test_postgres_the_record_filter_walk_holds_what_the_access_check_admits_of_a_collection(pg_provider, pg_db) -> None:
    # PostgreSQL's search read takes only a Collection's uploads (`_PINNED_CANDIDATES_TEMPLATE`), while check_access admits its records
    # of any origin. A Collection's records are written as uploads (`localKB/handlers/kb_service.py`, `localKB/push/service.py`) and its
    # connector streams no other origin, so only the generated world with connector-origin records sees the difference.
    found = await collection_walk_findings(pg_provider, PgLayer(pg_provider, pg_db), org_of=lambda ns: _hex(ns.org),
                                           skip=("collection_connector_origin",))
    assert not found, "\n".join(found)
