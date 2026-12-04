"""PostgreSQL: ``get_record_ids_matching`` gives the reference model's answer.

The same cases as ``tests/integration/graph_db/test_records_matching_real_backends.py`` (Neo4j, ArangoDB). Needs a
migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import json
import os
from typing import TYPE_CHECKING

import asyncpg
import pytest

from app.core.org_context import MissingOrgContext, OrgMismatch
from tests.integration.graph_db import records_matching_support as cases
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

SEEDS = range(int(os.environ.get("PEOPLE_WORLD_SEED_BASE") or 0), int(os.environ.get("PEOPLE_WORLD_SEED_BASE") or 0)
              + int(os.environ.get("PEOPLE_WORLD_SEEDS") or 3))


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


async def test_unindexed_record_of_p_matches_people_p_not_q(store: PgStore) -> None:
    await cases.check_unindexed_record_of_p_matches_people_p_not_q(store)


async def test_people_both_directions_and_clauses_and(store: PgStore) -> None:
    await cases.check_people_both_directions_and_clauses_and(store)


async def test_other_org_record_never_matches(store: PgStore) -> None:
    await cases.check_other_org_record_never_matches(store)


async def test_person_of_other_org_on_this_org_record_never_matches(store: PgStore) -> None:
    await cases.check_person_of_other_org_on_this_org_record_never_matches(store)


async def test_same_email_person_in_two_orgs_matches_only_own(store: PgStore) -> None:
    await cases.check_same_email_person_in_two_orgs_matches_only_own(store)


async def test_deleted_placeholder_internal_never_match(store: PgStore) -> None:
    await cases.check_deleted_placeholder_internal_never_match(store)


@pytest.mark.slow
@pytest.mark.timeout(3600)
async def test_differential_against_resolve_people_scope_on_indexed_records(store: PgStore) -> None:
    await cases.check_differential_against_resolve_people_scope_on_indexed_records(store, SEEDS)


async def test_over_cap_raises_and_empty_reads_nothing(store: PgStore) -> None:
    await cases.check_over_cap_raises_and_empty_reads_nothing(store)


async def test_store_outage_raises(store: PgStore, monkeypatch: pytest.MonkeyPatch) -> None:
    world = cases.title_world()
    await store.load(world)

    async def down(*_a: object, **_k: object) -> None:
        raise ConnectionError("store down")

    monkeypatch.setattr(store.provider, "_q", down)
    with store.scope(cases.ORG_A):
        with pytest.raises(ConnectionError):
            await store.provider.get_record_ids_matching([cases.U_PRIYA_PDF], store.org(cases.ORG_A))


async def test_no_bound_org_raises(store: PgStore) -> None:
    """No org bound: the read raises, never answers empty (row-level security on graph.nodes is the defence behind it)."""
    world = cases.title_world()
    await store.load(world)
    a = store.org(cases.ORG_A)
    with pytest.raises(MissingOrgContext):
        await store.provider.get_record_ids_matching([cases.U_PRIYA_PDF], a)


async def test_other_bound_org_raises_org_mismatch(store: PgStore) -> None:
    world = cases.title_world()
    await store.load(world)
    a, b = store.org(cases.ORG_A), store.org(cases.ORG_B)
    with store.scope(cases.ORG_B):
        with pytest.raises(OrgMismatch):
            await store.provider.get_record_ids_matching([cases.U_PRIYA_PDF], a)
    with store.scope(cases.ORG_B):
        assert await store.provider.get_record_ids_matching([cases.U_B], b) == frozenset({cases.U_B})







async def test_raw_cross_org_person_edge_never_matches(store: PgStore) -> None:
    """The provider's writers refuse an edge to another org's node, so this writes the rows directly: an org A edge
    to org B's Sam (whose node lives only in org B's partition), and an org A edge to a person node filed in org A's
    partition whose document says org B. Neither person is anyone in org A."""
    world = cases.title_world()
    await store.load(world)
    a, b = store.org(cases.ORG_A), store.org(cases.ORG_B)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("INSERT INTO graph.nodes (org_id, coll, id, doc) VALUES ($1, 'person', 'ghost', $2::jsonb)",
                          a, json.dumps({"orgId": b, "email": "ghost@globex.test"}))
        await con.execute(
            "INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc) VALUES "
            "($1, 'entityRelations', 'records', $2, 'users', $3, 'AUTHORED_BY', $4::jsonb), "
            "($1, 'entityRelations', 'records', $2, 'person', 'ghost', 'AUTHORED_BY', $4::jsonb)",
            a, cases.U_FOREIGN_AUTHOR, cases.SAM, json.dumps({"edgeType": "AUTHORED_BY"}))
    finally:
        await con.close()
    foreign = [{"userIds": [cases.SAM], "personIds": ["ghost"], "outTypes": ["AUTHORED_BY"], "inTypes": []}]
    with store.scope(cases.ORG_A):
        assert await store.provider.get_record_ids_matching([cases.U_FOREIGN_AUTHOR], a, people=foreign) == frozenset()
        # the same rows with a person of org A do match: the probe reads the raw edges
        await_ids = await store.provider.get_record_ids_matching(
            [cases.U_PRIYA_PDF], a, people=[{"userIds": [cases.PRIYA], "personIds": [], "outTypes": ["AUTHORED_BY"], "inTypes": []}])
    assert await_ids == frozenset({cases.U_PRIYA_PDF})

