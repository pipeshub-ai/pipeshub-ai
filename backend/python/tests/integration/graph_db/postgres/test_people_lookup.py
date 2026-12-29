"""PostgreSQL: ``GET /search/people`` lists only people linked to a record the caller can read, through the route with
the product's own reader-checked map and people lookup.

The same cases as ``tests/integration/graph_db/test_people_lookup_real_backends.py`` (Neo4j, ArangoDB), on the
oracle's worlds written through the provider. Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login`
DSN), PG_POOLER=none. Each world gets orgs of its own, so nothing one load writes is seen by another.
"""
from __future__ import annotations

import json
import logging
import os
import uuid
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import asyncpg
import pytest

from app.config.constants.arangodb import CollectionNames, Connectors
from app.core.org_context import OrgContext, bind
from app.schema.arango.documents import record_schema
from app.services.graph_db.postgres import entity_access, record_status
from app.services.graph_db.postgres.kg.reader import seeks
from tests.integration.graph_db import people_lookup_support as cases
from tests.integration.graph_db import (
    test_record_query_real_backends as record_query_world,
)
from tests.integration.graph_db.people_candidates_support import with_org_ids
from tests.integration.graph_db.test_people_lookup_real_backends import (  # noqa: F401 -- run here on ``seeded``
    test_an_unreadable_record_never_takes_a_place_in_the_window,
    test_hidden_records_without_a_source_time_never_change_the_answer,
    test_other_org_and_deleted_records_are_never_paged,
    test_pages_neither_skip_nor_repeat_with_ties_and_undated,
    test_readable_records_that_share_a_millisecond_or_have_no_source_time_are_paged,
    test_recent_authors_list_this_orgs_readable_people_each_found_by_email,
    test_records_that_move_between_pages_leave_the_others_read_once,
    test_the_recent_keys_pages_never_skip_or_repeat_a_record,
)
from tests.integration.graph_db.test_record_query_real_backends import Graph
from tests.integration.real_graph import connect_postgres
from tests.unit.modules.retrieval.people_oracle import seed_into

from .pg_support import new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractContextManager

    from app.core.db import KernelDB, Tx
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

    async def remove_node_only(self, org: str, key: str, collection: str) -> None:
        """Remove one document and leave its edges: no foreign key ties an edge to its ends."""
        with self.org_ctx(org):
            await self.provider._q(lambda tx: tx.execute(
                "DELETE FROM graph.nodes WHERE org_id = $1 AND coll = $2 AND id = $3", org, collection, key), None, write=True)

    async def add_user_node(self, org: str, key: str, email: str, name: str) -> None:
        first, _, last = name.partition(" ")
        doc = {"id": key, "orgId": org, "email": email, "fullName": name, "firstName": first, "lastName": last}
        with self.org_ctx(org):
            await self.provider.batch_upsert_nodes([{"_key": key, **{k: v for k, v in doc.items() if k != "id"}}], "users")

    async def add_stray_membership(self, org: str, user: str) -> None:
        """An edge of this org from a user whose node is another org's (the store matches no ends, so write it raw)."""
        with self.org_ctx(org):
            await self.provider._q(lambda tx: tx.execute(
                """INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, doc)
                   VALUES ($1, 'belongsTo', 'users', $2, 'organizations', $1, '{"entityType": "ORGANIZATION"}'::jsonb)""", org, user), None, write=True)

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
    """Exact before prefix, word and email-prefix matching, email widening and caller-first order unchanged."""
    await cases.check_matching_parity(store)


async def test_any_order_probe_decides_as_the_ordered_one(store: Store) -> None:
    """The existence probe's answer equals the newest-first walk's; its window reads no more than its size."""
    await cases.check_any_order_probe_decides_as_the_ordered_one(store)


async def test_by_key_walk_and_email_pages(store: Store) -> None:
    """A by-key window resumes after the last id of the one before, never capped; the email read pages by keyset."""
    await cases.check_by_key_walk_and_email_pages(store)


async def test_a_time_range_holds_every_window(store: Store) -> None:
    """The turn's dates bound the candidates before the cap, window and offset in every mode; other orgs stay out."""
    await cases.check_time_range_holds_every_window(store)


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
    """Bench (speed.yml, nightly; PEOPLE_SCALE_SIZES sets the sizes, default 2,000 and 20,000 records)."""
    sizes = [int(n) for n in (os.environ.get("PEOPLE_SCALE_SIZES") or "2000 20000").split()]
    await cases.check_broad_prefix_at_scale(store, sizes, hidden_decides=True)


# ---- the empty-name list over the record-query world, the cases of ../test_people_lookup_real_backends.py ----------------------------
@pytest.fixture(params=["table", "documents"])
async def seeded(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Graph]:
    """The world of ``test_record_query_real_backends``, whose records Ann can read only in part. ``table``: ``graph.record_status`` holds every record of
    the org, as once its first pass is through, and the pages are read from it; ``documents``: it does not yet, and they are read from the records."""
    for name in ("_drop_state_category", "_drop_iteration_ids"):      # shapes of older tickets, which nothing here reads
        monkeypatch.setattr(record_query_world, name, AsyncMock())
    async with connect_postgres(logging.getLogger("recent-people-pg")) as (graph, db, org):
        g = Graph(graph, org, new_org(), {c: f"{org}-app-{c.value.lower()}" for c in (Connectors.ZENDESK, Connectors.JIRA, Connectors.SALESFORCE)},
                  work_app=f"{org}-app-linear")
        await record_query_world._seed(g)
        if request.param == "table":
            await fill_record_status(db, org)
        yield g


async def fill_record_status(db: KernelDB, org: str) -> None:
    while await record_status.run(db, org):
        pass
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        assert await db.run(lambda tx: record_status.kept(tx, org))


@pytest.mark.parametrize("filled", [True, False], ids=["table", "documents"])
async def test_an_empty_name_tells_nothing_of_records_it_may_not(store: Store, monkeypatch: pytest.MonkeyPatch, filled: bool) -> None:
    if filled:
        load = store.load

        async def load_and_fill(world: World) -> None:
            await load(world)
            for org in store.org_ids.values():
                await fill_record_status(store.provider._db, org)
        monkeypatch.setattr(store, "load", load_and_fill)
    await cases.check_an_empty_name_tells_nothing_of_records_it_may_not(store)


@pytest.mark.parametrize("filled", [True, False], ids=["table", "documents"])
@pytest.mark.parametrize("named_max", [10_000, 3], ids=["few-named", "many-named"])
async def test_recent_keys_equal_a_plain_reading(monkeypatch: pytest.MonkeyPatch, filled: bool, named_max: int) -> None:
    """Every way a page is read (by the table, from the documents, by the keys a small selection names) gives the plain reading."""
    monkeypatch.setattr(entity_access, "_RECENT_NAMED_MAX", named_max)
    async with connect_postgres(logging.getLogger("recent-keys-pg")) as (graph, db, org):
        if filled:      # an org with nothing in it is taken for an erased one, and the table is not marked whole
            await graph.batch_upsert_nodes([{"_key": org, "id": org, "name": "Acme", "isActive": True}], CollectionNames.ORGS.value)
            await fill_record_status(db, org)
        await cases.check_recent_keys_equal_a_plain_reading(graph, org)


@pytest.mark.parametrize("named_max", [2, 3, 4, 5])
async def test_groups_that_share_records_leave_none_out(monkeypatch: pytest.MonkeyPatch, named_max: int) -> None:
    """Two selected groups hold two records in common: a list of their members cut at the bound can hold fewer records than the bound and still not be whole."""
    monkeypatch.setattr(entity_access, "_RECENT_NAMED_MAX", named_max)
    async with connect_postgres(logging.getLogger("recent-groups-pg")) as (graph, db, org):
        await graph.batch_upsert_nodes([
            {"_key": r, "orgId": org, "connectorId": "app", "indexingStatus": "COMPLETED", "updatedAtTimestamp": 1_000 + i} for i, r in enumerate("abcd")], "records")
        await graph.batch_create_edges([{"from_id": r, "from_collection": "records", "to_id": g, "to_collection": "recordGroups"} for g, of in (("g1", "abc"), ("g2", "abd")) for r in of],
                                       "belongsTo")
        await fill_record_status(db, org)
        got = await graph.get_recent_record_keys(org, connector_ids=["app"], limit=10, within=[{"apps": [], "groups": ["g1", "g2"], "records": []}])
        assert [k.id for k in got] == ["d", "c", "b", "a"]


@pytest.mark.parametrize("filled", [True, False], ids=["table", "documents"])
async def test_a_record_that_keeps_an_indexed_copy_is_listed_whatever_its_status(filled: bool) -> None:
    """Every status the schema lets a stored record have, the retired one of old records too, read each of the three ways."""
    statuses = record_schema["rule"]["properties"]["indexingStatus"]["enum"]
    async with connect_postgres(logging.getLogger("recent-status-pg")) as (graph, db, org):
        await graph.batch_upsert_nodes([
            {"_key": s, "orgId": org, "connectorId": "app", "indexingStatus": s, "hasIndexedCopy": True, "updatedAtTimestamp": 1_000 + i} for i, s in enumerate(statuses)], "records")
        if filled:
            await fill_record_status(db, org)
        paged = await graph.get_recent_record_keys(org, connector_ids=["app"], limit=50)
        named = await graph.get_recent_record_keys(org, connector_ids=["app"], limit=50, within=[{"apps": [], "groups": [], "records": statuses}])
    assert [k.id for k in paged] == [k.id for k in named] == statuses[::-1]


def _reads(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The nodes of a plan that read a table."""
    return ([plan] if "Relation Name" in plan else []) + [r for p in plan.get("Plans", ()) for r in _reads(p)]


async def test_a_page_reads_the_status_table_in_its_order_and_only_its_own_rows_by_key() -> None:
    """An organisation holds a million records and the picker waits three seconds: a page may read no more of them than it holds. This org is unknown to the
    planner's statistics, as one is after a large sync: a plain lookup by id then reads the org's records once for each row of the page."""
    size = 20
    async with connect_postgres(logging.getLogger("recent-plan-pg")) as (graph, db, org):
        await graph.batch_upsert_nodes([
            {"_key": f"r{i:03}", "orgId": org, "connectorId": f"app{i % 2}", "indexingStatus": "COMPLETED", "updatedAtTimestamp": 1_000 + i} for i in range(400)], "records")
        await fill_record_status(db, org)

        async def explain(tx: Tx) -> str:
            async with seeks(tx):
                return await tx.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + entity_access._RECENT_SQL, org, ["app0", "app1"], None, size, *entity_access._RECENT_START,
                                         entity_access._STATUSES)
        reads = _reads(json.loads(await graph._q(explain, None))[0]["Plan"])
        nodes = [r for r in reads if r["Relation Name"].startswith("nodes")]
        states = [r for r in reads if r["Relation Name"] == "record_status"]
        assert nodes and states and len(nodes) + len(states) == len(reads), reads
        keyed = [(r["Index Name"], r["Index Cond"], r["Actual Rows"] * r["Actual Loops"]) for r in nodes]
        assert all(name.endswith("_pkey") and "(id >= " in cond and read <= size for name, cond, read in keyed), keyed
        ranged = [(r["Index Name"], r["Actual Rows"]) for r in states]
        assert all(name == "record_status_listed" and read <= size for name, read in ranged), ranged


async def test_member_whose_node_is_gone(store: Store) -> None:
    await cases.check_member_whose_node_is_gone(store)


async def test_other_orgs_dangling_member(store: Store) -> None:
    await cases.check_other_orgs_dangling_member(store)


async def test_reused_key_of_a_dangling_member(store: Store) -> None:
    await cases.check_reused_key_of_a_dangling_member(store)


async def test_stray_membership_edge_from_another_org(store: Store) -> None:
    await cases.check_stray_membership_edge_from_another_org(store)
