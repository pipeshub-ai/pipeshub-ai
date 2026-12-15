"""PostgreSQL: the per-person candidate query keeps to the roles asked and to the asking org.

The same cases as ``tests/integration/graph_db/test_people_candidates_real_backends.py`` (Neo4j, ArangoDB), on the oracle's
spec world written through the provider. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.postgres import entity_access
from tests.integration.graph_db import people_candidates_support as cases
from tests.unit.modules.retrieval.people_oracle import seed_into

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.common.utils import EntityCandidateRows
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    from tests.unit.modules.retrieval.people_world import World

pytestmark = pytest.mark.integration

TEST_CAP = 5


class Store:
    def __init__(self, provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> None:
        self.provider, self.org_ctx = provider, org_ctx
        # The store takes only 24-character hex org ids. Each test has orgs of its own, so what one test writes is nothing of another's.
        self.org_ids = {cases.ORG_A: uuid.uuid4().hex[:24], cases.ORG_B: uuid.uuid4().hex[:24]}

    async def load(self, world: World) -> None:
        await seed_into(self.provider, cases.with_org_ids(world, self.org_ids), org_scope=self.org_ctx)

    async def read(self, org_id: str, nodes: list[tuple[str, str]], roles: list[str]) -> EntityCandidateRows:
        org_id = self.org_ids[org_id]
        ref = cases.candidate_ref(nodes, roles, org_id)
        with self.org_ctx(org_id):
            out = await self.provider.get_entity_candidate_records([ref], org_id, limit_per_entity=50)
        return out[("person", ref["id"])]


@pytest.fixture
async def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager], monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Store]:
    monkeypatch.setattr(entity_access, "ENTITY_CANDIDATE_SCAN_CAP", TEST_CAP)
    opened = Store(pg_provider, org_ctx)
    await opened.load(cases.spec_world())
    yield opened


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
        await store.load(cases.capped_world(authored - 1))  # P1 is the first one she authored
        return await store.read(cases.ORG_A, [("users", cases.PRIYA)], ["author"])

    await cases.check_cap_reports_truncation(read_capped, TEST_CAP)
