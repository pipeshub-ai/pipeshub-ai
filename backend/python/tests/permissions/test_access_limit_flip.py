"""A connector's access limit flips null -> CREATOR -> ORG -> null -> CREATOR -> NONE in place, with the search access-list cache warm
and never dropped (the worst case: an invalidation lost or still settling), on Neo4j and ArangoDB. After each flip, with no
wait: the access check equals the oracle on every viewer x node pair, the search access list names no record of a limited connector the oracle
denies, and entity search and the team list reach the limited connector as its limit says. A tightening is seen at
once because the gate is read live; the cache keeps only what a connector holds, never who passes its gate. CREATOR
leaves A record-level, so it runs with the entry of the unlimited steps warm; an app-level step is read live and never cached.
(PostgreSQL: ``graph_db/postgres/test_access_limit_flip_pg.py``.) Needs the throwaway stores of
`tests/integration/graph_permissions/docker-compose.yml`."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from neo4j import AsyncGraphDatabase

from app.config.constants.arangodb import AccessLimit, CollectionNames
from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from . import oracle
from .graph import TS, compile_world
from .layers import world_org
from .limit_reach import org_apps, reach_findings
from .scenario import load_all
from .test_access_limit_reach import _listed

if TYPE_CHECKING:
    from .model import World

_NOTIFY = (
    "app.connectors.core.base.data_processor.data_source_entities_processor."
    "notify_connector_permissions_changed"
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]

# (accessLimit, permissionModel) as the processor writes them: CREATOR leaves the connector type's model (here record-level, no
# model), ORG is written with APP_LEVEL and a cleared limit restores the type's model. The CREATOR with APP_LEVEL is a connector
# limited to its creator while it was still written APP_LEVEL: no reader honours that model, before anything puts it right. The
# last ones close it to everybody: under the older model, and as closing writes it now, with the model left alone, right after it was open.
STEPS = [
    (None, None), ("CREATOR", None), ("ORG", "APP_LEVEL"), (None, None), ("CREATOR", None),
    ("CREATOR", "APP_LEVEL"), ("NONE", "APP_LEVEL"), (None, None), ("NONE", None),
]


def flip_world() -> World:
    """RULE-L11: one connector A every link kind reaches, from inside and outside the org, and a connector B never limited.
    A's creator holds a link to it: one without a link reads nothing of it, limited or not."""
    world = next(s.final_world() for s in load_all() if s.id == "RULE-L11")
    return world.with_node(replace(world.node("A"), created_by="u_uar"))


def at_step(world: World, limit: str | None, model: str | None) -> World:
    return world.with_node(replace(world.node("A"), access_limit=limit, model=model))


async def _set_neo4j(settings: dict, app: str, limit: str | None, model: str | None) -> None:
    driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
    try:
        async with driver.session(database=settings["database"]) as session:
            await session.run("MATCH (a:App {id: $id}) SET a.accessLimit = $limit, a.permissionModel = $model", id=app, limit=limit, model=model)
    finally:
        await driver.close()


async def _set_arango(settings: dict, app: str, limit: str | None, model: str | None) -> None:
    base = settings["url"].rstrip("/")
    async with aiohttp.ClientSession(auth=aiohttp.BasicAuth(settings["username"], settings["password"])) as session:
        # keepNull: a cleared limit is stored null, as the product stores it on ArangoDB
        async with session.patch(f"{base}/_db/{settings['db']}/_api/document/apps/{app}?keepNull=true",
                                 json={"accessLimit": limit, "permissionModel": model}) as resp:
            assert resp.status in (200, 201, 202), await resp.text()


async def step_findings(provider, world, graph, ns, team=None, *, bound_org: str | None = None) -> list[str]:
    """The access check, the search access list, entity search and the team list of every viewer against the oracle.
    Every read runs under one bound org, as a request of one of the world's viewers binds it: the world's own, or ``bound_org`` for
    a store that keeps the world under another id (PostgreSQL hexes it). A provider must not bind a second org inside it."""
    with for_org(bound_org, job="permission-conformance") if bound_org else world_org(ns):
        return await _step_findings(provider, world, graph, ns, team)


async def _step_findings(provider, world, graph, ns, team=None) -> list[str]:
    found: list[str] = []
    asked = [n.id for n in world.nodes]
    store = oracle.Store(graph)
    limited = {n["id"] for n in graph["nodes"] if n["kind"] == "App" and n["props"].get("accessLimit") is not None}
    limited_app = {n["id"]: n["props"].get("connectorId") in limited for n in graph["nodes"] if n["kind"] == "Record"}
    for viewer in world.users():
        user = ns.id(viewer)
        who = oracle.viewer(store, user, ns.org)
        want = {n for n in asked if oracle.verdict(store, who, ns.id(n)).admitted}
        check = await provider.check_access(user, ns.org, node_ids=[ns.id(n) for n in asked])
        got = {ns.local(n) for n in check.node_ids - check.placeholder_ids}
        found += [f"check {viewer}: over-admits {sorted(got - want)}"] if got - want else []
        found += [f"check {viewer}: under-admits {sorted(want - got)}"] if want - got else []
        listed = await provider.get_accessible_virtual_record_ids(user, ns.org, raise_on_error=True)
        # Only a limited connector's records: on an unlimited one the list is a pre-filter that every search hit is
        # re-checked after (retrieval_service._keep_permitted_hits), and it is allowed to be wider there.
        leaked = sorted(ns.local(r) for r in listed.values() if limited_app.get(r) and ns.local(r) not in want)
        found += [f"search {viewer}: lists records it may not read {leaked}"] if leaked else []
    found += await reach_findings(world, graph, ns, lambda u: provider.get_entity_access_context(u, ns.org), team)
    return found


async def test_flipping_the_limit_is_seen_at_once_with_the_search_cache_warm(graph_layers, neo4j_settings, arango_settings) -> None:
    base = flip_world()
    for layer in graph_layers:
        provider = layer._provider
        kept = getattr(provider, "accessible_records_cache", None)
        redis = FakeRedis()
        if layer.name == "neo4j":      # the one store that reads this cache
            provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), redis, 300, True)
        set_limit = _set_neo4j if layer.name == "neo4j" else _set_arango
        settings = neo4j_settings if layer.name == "neo4j" else arango_settings
        try:
            await layer.preload([base])
            ns = await layer._ns(base)
            prefix = layer._prefix[base]
            team = (lambda u, p=provider, o=ns.org: p._get_user_accessible_team_app_keys(u, org_id=o)) if layer.name == "arango" \
                else (lambda u, p=provider, o=ns.org: p._get_user_accessible_team_app_ids(u, org_id=o))
            found: list[str] = []
            for i, (limit, model) in enumerate(STEPS):
                await set_limit(settings, ns.id("A"), limit, model)
                world = at_step(base, limit, model)
                graph = layer.shape(compile_world(world, prefix))
                found += [f"{layer.name} step {i} ({limit}): {b}" for b in await step_findings(provider, world, graph, ns, team)]
                if layer.name == "neo4j" and model == "APP_LEVEL" and limit != "CREATOR":
                    # An app-level step reads A live: no connector-level entry is written, so none can be stale.
                    assert not any(":capp:" in k for k in [*redis.strings, *redis.hashes]), \
                        f"step {i}: an app-level connector's search map was cached"
            assert not found, "\n".join(found[:40])
        finally:
            provider.accessible_records_cache = kept
            await layer.release([base])


async def nobody_findings(provider, world, graph, ns, team, *, org: str | None = None) -> list[str]:
    """What connector A, limited to NONE, still shows each viewer, its creator included: empty when nothing does. Asked
    directly, not of the oracle, so a limit read as "no limit" anywhere cannot agree with itself. ``org`` is the id the
    store keeps the world's org under, where that is not ``ns.org``."""
    org = org or ns.org
    app = ns.id("A")
    mine = {n["id"] for n in graph["nodes"] if n["props"].get("connectorId") == app} | {app}
    asked = [n.id for n in world.nodes]
    records = {n["id"] for n in graph["nodes"] if n["kind"] == "Record" and n["id"] in mine}
    found: list[str] = []
    for viewer in world.users():
        user = ns.id(viewer)
        check = await provider.check_access(user, org, node_ids=[ns.id(n) for n in asked])
        found += [f"check {viewer}: {sorted(ns.local(n) for n in check.node_ids & mine)}"] if check.node_ids & mine else []
        listed = set((await provider.get_accessible_virtual_record_ids(user, org, raise_on_error=True)).values()) & records
        found += [f"search {viewer}: {sorted(ns.local(r) for r in listed)}"] if listed else []
        ctx = await provider.get_entity_access_context(user, org)
        found += [f"entity search {viewer}: lists A"] if app in {a["id"] for a in (ctx or {}).get("apps", [])} else []
        found += [f"team list {viewer}: lists A"] if app in await team(user) else []
        for name, apps in (await _listed(provider, org)(user, True)).items():
            found += [f"connectors page ({name}) {viewer}: lists A"] if app in apps else []
    return found


async def test_limit_none_lets_nobody_read_and_nobody_list(graph_layers) -> None:
    """``AccessLimit.NONE``, written by the processor as the product writes it: not even the connector's creator reads or
    lists it. An admin's connectors page still shows it, to manage it."""
    base = flip_world()
    for layer in graph_layers:
        provider = layer._provider
        await layer.preload([base])
        try:
            ns = await layer._ns(base)
            graph = layer._compiled(base)
            app, creator = ns.id("A"), ns.id(base.node("A").created_by)
            team = (lambda u, p=provider, o=ns.org: p._get_user_accessible_team_app_keys(u, org_id=o)) if layer.name == "arango" \
                else (lambda u, p=provider, o=ns.org: p._get_user_accessible_team_app_ids(u, org_id=o))
            with world_org(ns):
                await provider.batch_create_edges(
                    [{"from_id": ns.org_node, "from_collection": CollectionNames.ORGS.value, "to_id": a,
                      "to_collection": CollectionNames.APPS.value, "createdAtTimestamp": TS} for a in org_apps(graph, ns)],
                    collection=CollectionNames.ORG_APP_RELATION.value)
                before = await nobody_findings(provider, base, graph, ns, team)
                assert any(f.startswith(f"check {base.node('A').created_by}") for f in before), \
                    f"{layer.name}: the control read nothing, so an empty answer would prove nothing"

                processor = DataSourceEntitiesProcessor(MagicMock(), GraphDataStore(MagicMock(), provider), AsyncMock())
                processor.org_id = ns.org
                with patch(_NOTIFY, new=AsyncMock()):
                    await processor.set_access_limit(app, AccessLimit.NONE)

                found = await nobody_findings(provider, base, graph, ns, team)
                assert not found, f"{layer.name}: {found[:20]}"
                admin = await _listed(provider, ns.org)(creator, False)
                assert all(app in apps for apps in admin.values()), f"{layer.name}: an admin lost the connector: {admin.keys()}"
        finally:
            await layer.release([base])
