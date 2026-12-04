"""Against real servers: ``resolve_people_scope`` gives the reference model's answer on Neo4j 5.26 and ArangoDB 3.12.

The oracle's worlds are written through the provider (``seed_into``); the cases are in ``people_filter_support``. The
PostgreSQL provider runs the same cases in ``postgres/test_people_filter.py``.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_people_filter_real_backends.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.modules.retrieval.people_filter import PeopleScope, resolve_people_scope
from app.services.graph_db.arango import arango_http_provider as arango_module
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j import neo4j_provider as neo4j_module
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db import people_filter_support as cases
from tests.support import it_backends
from tests.unit.modules.retrieval.people_oracle import _group, app_of, department_key, seed_into, space_group, token

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from tests.unit.modules.retrieval.people_world import World

# The graph_fixed_keys files seed fixed node keys into one shared Neo4j and ArangoDB, so two xdist workers would
# overwrite each other's world. One group keeps them on one worker under `--dist loadgroup` (CI runs them serially).
pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.xdist_group("graph_fixed_keys")]

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
ARANGO_DB = "people_filter_it"
TEST_CAP = 5

logger = logging.getLogger("people-filter-it")

EDGE_COLLECTIONS = ("entityRelations", "belongsTo", "userAppRelation", "permission", "orgAppRelation")


def _handles(world: World) -> list[str]:
    """Every ``collection/key`` the world writes."""
    nodes = {f"users/{i}" for i in world.users} | {f"person/{i}" for i in world.person_nodes} | {f"records/{i}" for i in world.records}
    nodes |= {f"organizations/{o}" for o in world.orgs} | {f"apps/app-{o}" for o in world.orgs} | {f"recordGroups/rg-{o}" for o in world.orgs}
    nodes |= {f"groups/{g['group']}" for g in world.grants if "group" in g}
    nodes |= {f"recordGroups/{space_group(r['org'], r['space'])}" for r in world.records.values() if r.get("space")}
    nodes |= {f"namedEntities/{e}" for r in world.records.values() for e in r.get("mentions") or ()}
    nodes |= {f"departments/{department_key(r['org'], d)}" for r in world.records.values() for d in r.get("departments") or ()}
    # a record of another of the org's connectors (``app``): that connector and its group
    nodes |= {f"apps/{app_of(r)}" for r in world.records.values()}
    nodes |= {f"recordGroups/{_group(r['org'], app_of(r))}" for r in world.records.values()}
    return sorted(nodes)


async def _open_neo4j(monkeypatch: pytest.MonkeyPatch) -> Neo4jProvider:
    monkeypatch.setenv("NEO4J_URI", it_backends.endpoint("NEO4J_IT_URI"))
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    provider = Neo4jProvider(logger, MagicMock())
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("Neo4j connect returned False")
    return provider


async def _clear_neo4j(provider: Neo4jProvider, world: World) -> None:
    await provider.client.execute_query(
        "MATCH (n) WHERE n.orgId IN $orgs OR n.id IN $ids DETACH DELETE n",
        parameters={"orgs": list(world.orgs), "ids": [h.split("/", 1)[1] for h in _handles(world)]},
    )


async def _open_arango() -> ArangoHTTPProvider:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={
        "url": it_backends.endpoint("ARANGO_IT_URL"), "username": "root", "password": ARANGO_PASSWORD, "db": ARANGO_DB,
    })
    provider = ArangoHTTPProvider(logger, config_service)
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("ArangoDB connect returned False")
    await provider.ensure_schema()
    return provider


async def _clear_arango(provider: ArangoHTTPProvider, world: World) -> None:
    handles = _handles(world)
    for coll in EDGE_COLLECTIONS:
        await provider.http_client.execute_aql(
            f"FOR e IN {coll} FILTER e._from IN @h OR e._to IN @h REMOVE e IN {coll}", {"h": handles},
        )
    by_coll: dict[str, list[str]] = {}
    for handle in handles:
        coll, key = handle.split("/", 1)
        by_coll.setdefault(coll, []).append(key)
    for coll, keys in by_coll.items():
        await provider.http_client.execute_aql(f"FOR d IN {coll} FILTER d._key IN @k REMOVE d IN {coll}", {"k": keys})


class Store:
    def __init__(self, provider: Neo4jProvider | ArangoHTTPProvider, clear: Callable[[World], Awaitable[None]]) -> None:
        self.provider, self._clear = provider, clear
        self.loaded: list[World] = []

    async def load(self, world: World) -> None:
        await self._clear(world)
        await seed_into(self.provider, world)
        self.loaded.append(world)

    async def clear(self, world: World) -> None:
        await self._clear(world)

    async def scope(self, world: World, org: str, user: str, clauses: list[dict], accessible: dict[str, str]) -> PeopleScope:
        return await resolve_people_scope(self.provider, org_id=org, user_id=token(user), clauses=clauses, accessible=accessible)


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Store]:
    if request.param == "neo4j":
        provider = await _open_neo4j(monkeypatch)
        clear = lambda w: _clear_neo4j(provider, w)  # noqa: E731
    else:
        provider = await _open_arango()
        clear = lambda w: _clear_arango(provider, w)  # noqa: E731
    opened = Store(provider, clear)
    opened.cap_module = neo4j_module if request.param == "neo4j" else arango_module  # type: ignore[attr-defined]
    try:
        yield opened
    finally:
        for world in opened.loaded:
            await clear(world)
        await provider.disconnect()


async def test_matches_oracle_on_spec_world(store: Store) -> None:
    await cases.check_matches_oracle_on_spec_world(store)


async def test_unreadable_only_person_matches_nothing(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(store.cap_module, "ENTITY_CANDIDATE_SCAN_CAP", TEST_CAP)  # type: ignore[attr-defined]
    await cases.check_unreadable_only_person_matches_nothing(store, TEST_CAP)


async def test_key_shared_by_a_user_and_a_person_of_another_org(store: Store) -> None:
    await cases.check_key_shared_by_a_user_and_a_person_of_another_org(store)


@pytest.mark.slow
@pytest.mark.timeout(3600)  # 200 worlds nightly
async def test_generated_worlds(store: Store) -> None:
    await cases.check_generated_worlds(store)
