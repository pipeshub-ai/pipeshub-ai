"""PostgreSQL: the people filter (the clauses' people, then the record-filter engine) gives the reference model's answer.

The same cases as ``tests/integration/graph_db/test_people_filter_real_backends.py`` (Neo4j, ArangoDB), on the
oracle's worlds written through the provider. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login`
DSN), PG_POOLER=none. Each world gets orgs of its own, so nothing one load writes is seen by another.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from app.core.org_context import MissingOrgContext
from app.exceptions.graph_db_exceptions import PermissionVerificationUnavailableError
from app.modules.retrieval.people_filter import resolve_people_refs
from tests.integration.graph_db import people_filter_support as cases
from tests.integration.graph_db.people_candidates_support import with_org_ids
from tests.unit.modules.retrieval.people_oracle import seed_into, token

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    from tests.unit.modules.retrieval.people_world import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900)]

TEST_CAP = 5


class Store:
    def __init__(self, provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> None:
        self.provider, self.org_ctx = provider, org_ctx
        self.org_ids: dict[str, str] = {}

    async def load(self, world: World) -> None:
        # The store takes only 24-character hex org ids, fresh for each load.
        self.org_ids = {org: uuid.uuid4().hex[:24] for org in world.orgs}
        await seed_into(self.provider, with_org_ids(world, self.org_ids), org_scope=self.org_ctx)

    async def clear(self, world: World) -> None:
        """Nothing to clear: the next load writes into orgs of its own."""

    async def scope(self, world: World, org: str, user: str, clauses: list[dict], accessible: dict[str, str]) -> cases.PeopleScope:
        org_id = self.org_ids[org]
        with self.org_ctx(org_id):
            return await cases.engine_answer(self.provider, org_id, user, clauses)


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> Store:
    return Store(pg_provider, org_ctx)


async def test_matches_oracle_on_spec_world(store: Store) -> None:
    await cases.check_matches_oracle_on_spec_world(store)


async def test_unreadable_only_person_matches_nothing(store: Store, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RECORD_FILTER_K", str(TEST_CAP))
    await cases.check_unreadable_only_person_matches_nothing(store, TEST_CAP)


async def test_a_call_without_a_bound_org_raises(store: Store) -> None:
    world = cases.people_world()
    await store.load(world)
    org_id = store.org_ids[cases.ORG_A]
    # the store refuses a read with no org bound; the filter reports it as an outage, never as no match
    with pytest.raises(PermissionVerificationUnavailableError) as raised:
        await resolve_people_refs(store.provider, org_id=org_id, user_id=token(cases.PRIYA),
                                  clauses=[{"roles": ["author"], "self": True}])
    assert isinstance(raised.value.__cause__, MissingOrgContext)


async def test_key_shared_by_a_user_and_a_person_of_another_org(store: Store) -> None:
    await cases.check_key_shared_by_a_user_and_a_person_of_another_org(store)


@pytest.mark.slow
@pytest.mark.timeout(3600)  # 200 worlds nightly
async def test_generated_worlds(store: Store) -> None:
    await cases.check_generated_worlds(store)
