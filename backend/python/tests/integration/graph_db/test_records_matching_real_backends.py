"""Against real servers: ``get_record_ids_matching`` gives the reference model's
answer on Neo4j 5.26 and ArangoDB 3.12 (cases in ``records_matching_support``; PostgreSQL in
``postgres/test_records_matching.py``).

  cd backend/python && NEO4J_IT_URI=bolt://localhost:17687 ARANGO_IT_URL=http://localhost:18529 \\
    pytest tests/integration/graph_db/test_records_matching_real_backends.py -m integration
"""
from __future__ import annotations

import os
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest

from tests.integration.graph_db import records_matching_support as cases
from tests.integration.graph_db.title_store_support import GraphStore, open_store

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

SEEDS = range(int(os.environ.get("PEOPLE_WORLD_SEED_BASE") or 0), int(os.environ.get("PEOPLE_WORLD_SEED_BASE") or 0)
              + int(os.environ.get("PEOPLE_WORLD_SEEDS") or 3))


@pytest.fixture(params=["neo4j", "arango"])
async def store(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    async with open_store(request.param, monkeypatch) as opened:
        yield opened


async def test_unindexed_record_of_p_matches_people_p_not_q(store: GraphStore) -> None:
    await cases.check_unindexed_record_of_p_matches_people_p_not_q(store)


async def test_people_both_directions_and_clauses_and(store: GraphStore) -> None:
    await cases.check_people_both_directions_and_clauses_and(store)


async def test_other_org_record_never_matches(store: GraphStore) -> None:
    await cases.check_other_org_record_never_matches(store)


async def test_person_of_other_org_on_this_org_record_never_matches(store: GraphStore) -> None:
    await cases.check_person_of_other_org_on_this_org_record_never_matches(store)


async def test_same_email_person_in_two_orgs_matches_only_own(store: GraphStore) -> None:
    await cases.check_same_email_person_in_two_orgs_matches_only_own(store)


async def test_deleted_placeholder_internal_never_match(store: GraphStore) -> None:
    await cases.check_deleted_placeholder_internal_never_match(store)


@pytest.mark.slow
@pytest.mark.timeout(3600)
async def test_differential_against_resolve_people_scope_on_indexed_records(store: GraphStore) -> None:
    await cases.check_differential_against_resolve_people_scope_on_indexed_records(store, SEEDS)


async def test_over_cap_raises_and_empty_reads_nothing(store: GraphStore) -> None:
    await cases.check_over_cap_raises_and_empty_reads_nothing(store)


async def test_store_outage_raises(store: GraphStore) -> None:
    """A failed query raises: never "no record matches"."""
    world = cases.title_world()
    await store.load(world)

    async def down(*_a: object, **_k: object) -> None:
        raise ConnectionError("store down")

    target = store.provider.client if store.kind == "neo4j" else store.provider.http_client
    with patch.object(target, "execute_query" if store.kind == "neo4j" else "execute_aql", down):
        with pytest.raises(ConnectionError):
            await store.provider.get_record_ids_matching([cases.U_PRIYA_PDF], cases.ORG_A)






