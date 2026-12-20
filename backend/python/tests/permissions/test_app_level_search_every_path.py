"""The search access list of an app that opens every record (APP_LEVEL) on every read path, on a real Neo4j and ArangoDB.

A record of such an app is admitted to whoever passes the app's gate (RULE-K01, RULE-K02), however it is filed: only BELONGS_TO the app, under a
group that does not inherit, or down an inheritance chain. The search access list must name each of them whether it is read through the cache, live
(cache off), with a metadata filter, with a time range, inside a shared timeline walk, as copies or pinned to some virtual record ids: a read
that walks the inheritance edges alone leaves the first two out, and search then silently returns fewer results. (PostgreSQL: ``graph_db/postgres/test_app_level_search_every_path_pg.py``.)
Needs the throwaway stores of `tests/integration/graph_permissions/docker-compose.yml`."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest
from neo4j import AsyncGraphDatabase

from app.core.org_context import for_org
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.dated_scope import shared_dated_scope
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from . import oracle
from .graph import Namespace, compile_world
from .layers import arango_layer, neo4j_layer
from .model import Gate, Node, Parent, Principal, World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

CREATED = 1_700_000_000_000
CATEGORY = "app-level-every-path"
SINCE = {"source_created_after_ms": CREATED - 1}

# name: (filters, time range, in a shared timeline walk, as copies, pinned to the world's virtual record ids)
READS: dict[str, tuple[dict | None, dict | None, bool, bool, bool]] = {
    "cache off": (None, None, False, False, False),
    "metadata filter": ({"categories": [CATEGORY]}, None, False, False, False),
    "time range": (None, SINCE, False, False, False),
    "timeline": (None, SINCE, True, False, False),
    "copies": (None, None, False, True, False),
    "pinned": (None, None, False, False, True),
}


def world() -> World:
    """u passes A's gate. `alone` only belongs to A, `filed` sits under a group that does not inherit, `walked` inherits from A through a
    group. B is record-level: its record inherits from nothing, so no one reaches it."""
    return World(
        principals=(Principal("u"),),
        nodes=(
            Node("A", "app", model="APP_LEVEL"),
            Node("alone", "record", connector="A", rule="RESTRICTED", belongs=("A",)),
            Node("S", "group", connector="A", rule="RESTRICTED", parents=(Parent("A"),), belongs=("A",)),
            Node("filed", "record", connector="A", rule="RESTRICTED", parents=(Parent("S"),), belongs=("S",)),
            Node("T", "group", connector="A", parents=(Parent("A"),), inherits=("A",), belongs=("A",)),
            Node("walked", "record", connector="A", parents=(Parent("T"),), inherits=("T",), belongs=("T",)),
            Node("B", "app"),
            Node("other", "record", connector="B", rule="RESTRICTED", belongs=("B",)),
        ),
        gates=(Gate("u", "A"), Gate("u", "B")),
    )


def admitted(w: World, prefix: str) -> set[str]:
    """The records the access check admits u, by the oracle."""
    store, ns = oracle.Store(compile_world(w, prefix)), Namespace(prefix)
    who = oracle.viewer(store, ns.id("u"), ns.org)
    return {n.id for n in w.nodes if n.kind == "record" and oracle.verdict(store, who, ns.id(n.id)).admitted}


async def listed(provider: Any, ns: Namespace, read: str, org: str | None = None) -> set[str]:  # noqa: ANN401
    """The records u's search access list names, read the way ``read`` says, inside ``org`` (default the world's)."""
    filters, time_range, timeline, copies, pin = READS[read]
    org = org or ns.org
    pinned = {"virtual_record_ids": [ns.id(f"v-{r}") for r in ("alone", "filed", "walked", "other")]} if pin else {}
    with for_org(org, job="permission-conformance"):
        if copies:
            found = await provider.get_accessible_virtual_record_copies(ns.id("u"), org, filters=filters, time_range=time_range)
            return {ns.local(r) for ids in found.values() for r in ids}
        if timeline:
            with shared_dated_scope(time_range):
                found = await provider.get_accessible_virtual_record_ids(
                    ns.id("u"), org, filters=filters, time_range=time_range, raise_on_error=True)
        else:
            found = await provider.get_accessible_virtual_record_ids(
                ns.id("u"), org, filters=filters, time_range=time_range, raise_on_error=True, **pinned)
    return {ns.local(r) for r in found.values()}


async def _date_and_file_neo4j(settings: dict, prefix: str) -> None:
    """Every record of the world dated and filed under one category, so a filtered read keeps all of them."""
    driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
    try:
        async with driver.session(database=settings["database"]) as session:
            await session.run(
                "MERGE (c:Categories {id: $cat, name: $name}) WITH c "
                "MATCH (r:Record) WHERE r.id STARTS WITH $prefix "
                "SET r.sourceCreatedAtTimestamp = $created, r.sourceLastModifiedTimestamp = $created "
                "MERGE (r)-[:BELONGS_TO_CATEGORY]->(c)",
                cat=f"{prefix}-category", name=CATEGORY, prefix=f"{prefix}-", created=CREATED)
    finally:
        await driver.close()


async def _date_and_file_arango(provider: Any, prefix: str) -> None:  # noqa: ANN401
    bound = {"prefix": f"{prefix}-", "cat": f"{prefix}-category", "created": CREATED}
    await provider.execute_query(
        "FOR r IN records FILTER STARTS_WITH(r._key, @prefix) UPDATE r WITH "
        "{sourceCreatedAtTimestamp: @created, sourceLastModifiedTimestamp: @created} IN records",
        bind_vars={"prefix": bound["prefix"], "created": CREATED})
    await provider.execute_query("INSERT {_key: @cat, name: @name} INTO categories", bind_vars={"cat": bound["cat"], "name": CATEGORY})
    await provider.execute_query(
        "FOR r IN records FILTER STARTS_WITH(r._key, @prefix) "
        "INSERT {_from: r._id, _to: CONCAT('categories/', @cat), createdAtTimestamp: @created} INTO belongsToCategory",
        bind_vars=bound)


async def _drop_category_arango(provider: Any, prefix: str) -> None:  # noqa: ANN401
    """The category and its edges, which the layer's release does not know."""
    await provider.execute_query(
        "FOR e IN belongsToCategory FILTER e._to == CONCAT('categories/', @cat) REMOVE e IN belongsToCategory",
        bind_vars={"cat": f"{prefix}-category"})
    await provider.execute_query("REMOVE {_key: @cat} IN categories OPTIONS {ignoreErrors: true}", bind_vars={"cat": f"{prefix}-category"})


async def test_neo4j_lists_every_record_of_an_app_level_connector_on_every_path(neo4j_provider, neo4j_settings) -> None:
    layer = neo4j_layer(neo4j_provider, neo4j_settings)
    w = world()
    kept = getattr(neo4j_provider, "accessible_records_cache", None)
    try:
        await layer.preload([w])
        prefix = layer._prefix[w]
        ns = Namespace(prefix)
        await _date_and_file_neo4j(neo4j_settings, prefix)
        want = admitted(w, prefix)
        assert want == {"alone", "filed", "walked"}, want
        neo4j_provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), FakeRedis(), 300, True)
        found = {"cache on": await listed(neo4j_provider, ns, "cache off"), "cache on, pinned": await listed(neo4j_provider, ns, "pinned")}
        neo4j_provider.accessible_records_cache = None
        found |= {read: await listed(neo4j_provider, ns, read) for read in READS}
        assert found == dict.fromkeys(found, want), found
    finally:
        neo4j_provider.accessible_records_cache = kept
        await layer.release([w])


async def test_arango_lists_every_record_of_an_app_level_connector_on_every_path(arango_provider, arango_settings) -> None:
    layer = arango_layer(arango_provider, arango_settings)
    w = world()
    try:
        await layer.preload([w])
        prefix = layer._prefix[w]
        await _date_and_file_arango(arango_provider, prefix)
        want = admitted(w, prefix)
        found = {read: await listed(arango_provider, Namespace(prefix), read) for read in READS}    # ArangoDB reads no cache
        assert found == dict.fromkeys(found, want), found
    finally:
        if w in layer._prefix:
            await _drop_category_arango(arango_provider, layer._prefix[w])
        await layer.release([w])
