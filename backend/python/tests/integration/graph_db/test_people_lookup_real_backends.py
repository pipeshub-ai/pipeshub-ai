"""Against real servers: ``GET /search/people`` lists only people linked to a record the caller can read, on Neo4j 5.26
and ArangoDB 3.12, through the route with the product's own entity access context and bounded people lookup.

The cases are in ``people_lookup_support``; the PostgreSQL provider runs them in ``postgres/test_people_lookup.py``.

  docker compose -f deployment/docker-compose/integration/docker-compose.integration.graph-db.yml \\
    up -d --wait neo4j-graph-it arango-graph-it
  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_people_lookup_real_backends.py -m integration
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import people_lookup_support as cases
from tests.integration.graph_db.test_people_filter_real_backends import (
    _clear_arango,
    _clear_neo4j,
    _open_arango,
    _open_neo4j,
)
from tests.unit.modules.retrieval.people_oracle import seed_into

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from tests.unit.modules.retrieval.people_world import World

# The graph_fixed_keys files seed fixed node keys into one shared Neo4j and ArangoDB, so two xdist workers would
# overwrite each other's world. One group keeps them on one worker under `--dist loadgroup` (CI runs them serially).
pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.xdist_group("graph_fixed_keys")]


class Store:
    def __init__(self, provider: Neo4jProvider | ArangoHTTPProvider, clear: Callable[[World], Awaitable[None]]) -> None:
        self.provider, self._clear = provider, clear
        self.loaded: list[World] = []

    async def load(self, world: World) -> None:
        await self._clear(world)
        await seed_into(self.provider, world)
        await cases.write_names(self.provider, world)
        self.loaded.append(world)

    async def clear(self, world: World) -> None:
        await self._clear(world)

    async def load_more(self, world: World) -> None:
        """More of a world already loaded, without clearing it."""
        await seed_into(self.provider, world)

    async def deactivate(self, world: World, user: str) -> None:
        await cases.deactivate(self.provider, world, user)

    def org(self, org: str) -> str:
        return org


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Store]:
    if request.param == "neo4j":
        provider = await _open_neo4j(monkeypatch)
        clear = lambda w: _clear_neo4j(provider, w)  # noqa: E731
    else:
        provider = await _open_arango()
        clear = lambda w: _clear_arango(provider, w)  # noqa: E731
    opened = Store(provider, clear)
    try:
        yield opened
    finally:
        for world in opened.loaded:
            await clear(world)
        await provider.disconnect()


async def test_prefix_returns_only_readable_people(store: Store) -> None:
    await cases.check_prefix_returns_only_readable_people(store)


async def test_outsider_only_for_readers_of_p2(store: Store) -> None:
    await cases.check_outsider_only_for_readers_of_p2(store)


async def test_other_org_and_same_email_never_listed(store: Store) -> None:
    await cases.check_other_org_and_same_email_never_listed(store)


async def test_unreadable_only_person_listed_nowhere(store: Store) -> None:
    await cases.check_unreadable_only_person_listed_nowhere(store)


async def test_removed_member_stays_listed_to_readers(store: Store) -> None:
    await cases.check_removed_member(store)


async def test_injection_chars_in_q_are_literal(store: Store) -> None:
    await cases.check_injection_chars_in_q_are_literal(store)


async def test_no_match_unreadable_and_other_org_alike(store: Store) -> None:
    await cases.check_no_match_unreadable_and_other_org_alike(store)



async def test_no_cap_exact_hit_or_namesake_decides(store: Store) -> None:
    await cases.check_no_cap_exact_hit_or_namesake_decides(store)


async def test_agent_scope(store: Store) -> None:
    await cases.check_agent_scope(store)

async def test_unindexed_record_author_offered(store: Store) -> None:
    """A person whose only readable record is not indexed is offered, as the Author filter finds it."""
    await cases.check_unindexed_record_author_offered(store)


async def test_connector_ids_narrow(store: Store) -> None:
    await cases.check_connector_ids_narrow(store)


async def test_matching_parity_with_the_lookup_it_replaces(store: Store) -> None:
    """R1-10: exact before prefix, word and email-prefix matching, email widening and caller-first order unchanged."""
    await cases.check_matching_parity(store)


async def test_any_order_probe_decides_as_the_ordered_one(store: Store) -> None:
    """The existence probe's answer equals the newest-first walk's; its window reads no more than its size."""
    await cases.check_any_order_probe_decides_as_the_ordered_one(store)


async def test_by_key_walk_and_email_pages(store: Store) -> None:
    """A by-key window resumes after the last id of the one before, never capped; the email read pages by keyset."""
    await cases.check_by_key_walk_and_email_pages(store)


async def test_three_copies_order(store: Store) -> None:
    """R3-1: an unreadable copy that the scope order meets first never decides which person stands for the content."""
    await cases.check_three_copies_order(store)


@pytest.mark.slow
@pytest.mark.timeout(3600)  # 200 worlds nightly
async def test_generated_worlds(store: Store) -> None:
    await cases.check_generated_worlds(store)


@pytest.mark.stress
@pytest.mark.timeout(7200)
async def test_broad_prefix_at_scale(store: Store) -> None:
    """Bench (stress-nightly; PEOPLE_SCALE_SIZES sets the sizes, default 2,000 and 20,000 records)."""
    sizes = [int(n) for n in (os.environ.get("PEOPLE_SCALE_SIZES") or "2000 20000").split()]
    await cases.check_broad_prefix_at_scale(store, sizes)
