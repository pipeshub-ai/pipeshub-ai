"""Against real servers: the per-person candidate query keeps to the roles asked and to the asking org, on Neo4j 5.26 and ArangoDB 3.12.

``get_entity_candidate_records`` reads a person ref's ``outTypes`` (record -> person edges) and ``inTypes`` (person -> record
edges). The oracle's spec world is written through the provider (``seed_into``); the cases are in ``people_candidates_support``.
The PostgreSQL provider runs the same cases in ``postgres/test_people_candidates.py``.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_people_candidates_real_backends.py -m integration
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.arango import arango_http_provider as arango_module
from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.neo4j import neo4j_provider as neo4j_module
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from tests.integration.graph_db import people_candidates_support as cases
from tests.support import it_backends
from tests.unit.modules.retrieval.people_oracle import seed_into

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.common.utils import EntityCandidateRows
    from tests.unit.modules.retrieval.people_world import World

# The graph_fixed_keys files seed fixed node keys into one shared Neo4j and ArangoDB, so two xdist workers would
# overwrite each other's world. One group keeps them on one worker under `--dist loadgroup` (CI runs them serially).
pytestmark = [pytest.mark.integration, pytest.mark.timeout(300), pytest.mark.xdist_group("graph_fixed_keys")]

NEO4J_PASSWORD = os.environ.get("NEO4J_IT_PASSWORD", "ensure-it-pass")
ARANGO_PASSWORD = os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass")
ARANGO_DB = "people_candidates_it"
TEST_CAP = 5

logger = logging.getLogger("people-candidates-it")

EDGE_COLLECTIONS = ("entityRelations", "belongsTo", "userAppRelation", "permission")


def _handles(world: World) -> tuple[list[str], list[str]]:
    """Every ``collection/key`` the world writes, and its org ids."""
    nodes = {f"users/{i}" for i in world.users} | {f"person/{i}" for i in world.person_nodes} | {f"records/{i}" for i in world.records}
    nodes |= {f"organizations/{o}" for o in world.orgs} | {f"apps/app-{o}" for o in world.orgs} | {f"recordGroups/rg-{o}" for o in world.orgs}
    nodes |= {f"groups/{g['group']}" for g in world.grants if "group" in g}
    return sorted(nodes), list(world.orgs)


async def _open_neo4j(monkeypatch: pytest.MonkeyPatch) -> Neo4jProvider:
    monkeypatch.setenv("NEO4J_URI", it_backends.endpoint("NEO4J_IT_URI"))
    monkeypatch.setenv("NEO4J_USERNAME", "neo4j")
    monkeypatch.setenv("NEO4J_PASSWORD", NEO4J_PASSWORD)
    monkeypatch.setenv("NEO4J_DATABASE", "neo4j")
    monkeypatch.setattr(neo4j_module, "ENTITY_CANDIDATE_SCAN_CAP", TEST_CAP)
    provider = Neo4jProvider(logger, MagicMock())
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("Neo4j connect returned False")
    return provider


async def _clear_neo4j(provider: Neo4jProvider, world: World) -> None:
    handles, orgs = _handles(world)
    await provider.client.execute_query(
        "MATCH (n) WHERE n.orgId IN $orgs OR n.id IN $ids DETACH DELETE n",
        parameters={"orgs": orgs, "ids": [h.split("/", 1)[1] for h in handles]},
    )


async def _open_arango(monkeypatch: pytest.MonkeyPatch) -> ArangoHTTPProvider:
    monkeypatch.setattr(arango_module, "ENTITY_CANDIDATE_SCAN_CAP", TEST_CAP)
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
    handles, _ = _handles(world)
    for coll in EDGE_COLLECTIONS:
        await provider.http_client.execute_aql(
            f"FOR e IN {coll} FILTER e._from IN @h OR e._to IN @h REMOVE e IN {coll}", {"h": handles},
        )
    for handle in handles:
        coll, key = handle.split("/", 1)
        await provider.http_client.execute_aql(f"FOR d IN {coll} FILTER d._key == @k REMOVE d IN {coll}", {"k": key})


class Store:
    """One provider with a world written into it, and the ways the cases ask it."""

    def __init__(self, provider: Neo4jProvider | ArangoHTTPProvider, clear: Callable[[World], Awaitable[None]]) -> None:
        self.provider, self._clear = provider, clear

    async def load(self, world: World) -> None:
        await self._clear(world)
        await seed_into(self.provider, world)

    async def read(self, org_id: str, nodes: list[tuple[str, str]], roles: list[str]) -> EntityCandidateRows:
        ref = cases.candidate_ref(nodes, roles, org_id)
        out = await self.provider.get_entity_candidate_records([ref], org_id, limit_per_entity=50)
        return out[("person", ref["id"])]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Store]:
    if request.param == "neo4j":
        provider = await _open_neo4j(monkeypatch)
        clear = lambda w: _clear_neo4j(provider, w)  # noqa: E731
    else:
        provider = await _open_arango(monkeypatch)
        clear = lambda w: _clear_arango(provider, w)  # noqa: E731
    opened = Store(provider, clear)
    await opened.load(cases.spec_world())
    try:
        yield opened
    finally:
        await clear(cases.spec_world())
        await clear(cases.capped_world(TEST_CAP + 1))
        await clear(cases.leaking_world())
        await clear(cases.decoy_world())
        await provider.disconnect()


async def test_author_ref_returns_only_authored_by(store: Store) -> None:
    await cases.check_author_ref_returns_only_authored_by(store.read)


async def test_in_edges_for_mentioned(store: Store) -> None:
    await cases.check_in_edges_for_mentioned(store.read)


async def test_a_role_edge_stored_the_other_way_round_counts(store: Store) -> None:
    await store.load(cases.decoy_world())
    await cases.check_role_edges_count_either_way(store.read)


async def test_other_org_ref_returns_nothing(store: Store) -> None:
    await store.load(cases.leaking_world())
    await cases.check_other_org_ref_returns_nothing(store.read)


async def test_cap_reports_truncation(store: Store) -> None:
    async def read_capped(authored: int) -> EntityCandidateRows:
        # the largest set first: a smaller one must not read what an earlier call left
        await store._clear(cases.capped_world(TEST_CAP + 1))
        await store.load(cases.capped_world(authored - 1))  # P1 is the first one she authored
        return await store.read(cases.ORG_A, [("users", cases.PRIYA)], ["author"])

    await cases.check_cap_reports_truncation(read_capped, TEST_CAP)
