"""PostgreSQL: ``GET /search/people`` lists only people linked to a record the caller can read, through the route with
the product's own reader-checked map and people lookup.

The same cases as ``tests/integration/graph_db/test_people_lookup_real_backends.py`` (Neo4j, ArangoDB), on the
oracle's worlds written through the provider. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login`
DSN), PG_POOLER=none. Each world gets orgs of its own, so nothing one load writes is seen by another.
"""
from __future__ import annotations

import os
import uuid
from typing import TYPE_CHECKING

import asyncpg
import pytest

from tests.integration.graph_db import people_lookup_support as cases
from tests.integration.graph_db.people_candidates_support import with_org_ids
from tests.unit.modules.retrieval.people_oracle import seed_into

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    from tests.unit.modules.retrieval.people_world import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(900), pytest.mark.pg_table_lock]


class Store:
    def __init__(self, provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> None:
        self.provider, self.org_ctx = provider, org_ctx
        self.org_ids: dict[str, str] = {}

    async def load(self, world: World) -> None:
        # The store takes only 24-character hex org ids, fresh for each load.
        self.org_ids = {org: uuid.uuid4().hex[:24] for org in world.orgs}
        mapped = with_org_ids(world, self.org_ids)
        await seed_into(self.provider, mapped, org_scope=self.org_ctx)
        await cases.write_names(self.provider, mapped, org_scope=self.org_ctx)

    async def analyze(self) -> None:
        """Statistics for the bench's world, called once it is all loaded (``_load_in_chunks``) and by no other test: a served database has
        them, and a bulk load leaves the planner without, which plans the person's edge join as a nested loop over every record. This ran as the
        store's role before, which may not analyse: ``permission denied to analyze``, a warning, nothing done, so no other test of the shared
        database had its statistics changed by it. Run as the admin, then, and only on the partitions that hold this store's orgs (one of
        the nodes and one of the edges for each)."""
        admin = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
        try:
            orgs = list(self.org_ids.values())
            for table in ("graph.nodes", "graph.edges"):
                leaves = [r[0] for r in await admin.fetch(f"SELECT DISTINCT tableoid::regclass::text FROM {table} WHERE org_id = ANY($1)", orgs)]
                assert len(leaves) <= len(orgs), f"{table}: {len(leaves)} partitions hold {len(orgs)} orgs"  # an org lives in one partition
                for leaf in leaves:
                    await admin.execute(f"ANALYZE {leaf}")
        finally:
            await admin.close()

    async def clear(self, world: World) -> None:
        """Nothing to clear: the next load writes into orgs of its own."""

    async def load_more(self, world: World) -> None:
        """More of the world last loaded, into the same orgs."""
        await seed_into(self.provider, with_org_ids(world, self.org_ids), org_scope=self.org_ctx)

    async def deactivate(self, world: World, user: str) -> None:
        await cases.deactivate(self.provider, with_org_ids(world, self.org_ids), user, org_scope=self.org_ctx)

    def org(self, org: str) -> str:
        return self.org_ids[org]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> Store:
    return Store(pg_provider, org_ctx)


async def test_prefix_returns_only_readable_people(store: Store) -> None:
    await cases.check_prefix_returns_only_readable_people(store)


async def test_members_listed_after_linked_people(store: Store) -> None:
    await cases.check_members_listed_after_linked_people(store)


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
@pytest.mark.timeout(1800)  # the nightly's own limit; a larger PEOPLE_SCALE_SIZES run by hand raises it
async def test_broad_prefix_at_scale(store: Store) -> None:
    """Bench (stress-nightly; PEOPLE_SCALE_SIZES sets the sizes, default 2,000 and 20,000 records)."""
    sizes = [int(n) for n in (os.environ.get("PEOPLE_SCALE_SIZES") or "2000 20000").split()]
    await cases.check_broad_prefix_at_scale(store, sizes, hidden_decides=True)


async def test_empty_name_lists_the_caller_alone(store: Store) -> None:
    """The recent-authors scan is not served on PostgreSQL (``get_recent_record_keys`` raises
    ``NotImplementedInPostgres``): an empty name answers the caller alone, never a 503."""
    from app.modules.retrieval.entity_permissions import EntityAccessContext
    from app.modules.retrieval.people_lookup import lookup_recent_people

    context = EntityAccessContext(
        org_id=uuid.uuid4().hex[:24], user_key="u1", app_level_app_ids=frozenset({"app-1"}),
        record_level_app_ids=frozenset(), record_group_ids=frozenset(), app_names={},
    )
    caller = {"id": "u1", "name": "Ada", "isCurrentUser": True}
    assert not store.provider.serves("get_recent_record_keys")
    assert await lookup_recent_people(
        store.provider, context, roles=("author",), limit=20, caller_nodes=[("users", "u1")], caller=caller,
    ) == [caller]
