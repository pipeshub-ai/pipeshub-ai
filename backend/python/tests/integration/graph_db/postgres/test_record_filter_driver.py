"""PostgreSQL: the record-filter engine's reader driver (cases in ``record_filter_driver_support``). Needs a migrated
database: PG_CORE_URL, PG_POOLER=none."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.core.org_context import MissingOrgContext
from tests.integration.graph_db import record_filter_access_paths_support as paths
from tests.integration.graph_db import record_filter_driver_support as drivers
from tests.integration.graph_db import record_filter_oracle_support as oracle
from tests.integration.graph_db.postgres.title_pg_store import PgStore

if TYPE_CHECKING:
    from collections.abc import Callable
    from contextlib import AbstractContextManager

    from app.services.graph_db.postgres.provider import PostgresGraphProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


@pytest.fixture
def store(pg_provider: PostgresGraphProvider, org_ctx: Callable[[str], AbstractContextManager]) -> PgStore:
    return PgStore(pg_provider, org_ctx)


async def test_the_readable_walk_equals_the_copies_enumeration(store: PgStore) -> None:
    await drivers.check_readable_equals_the_copies_walk(store, range(4))


async def test_the_readable_walk_without_an_org_raises(pg_provider: PostgresGraphProvider) -> None:
    with pytest.raises(MissingOrgContext):
        await pg_provider.record_filter_readable("tok-anyone", "org-none", connector_ids=["app-x"], filters={},
                                                 time_range=None, ceiling=10)
    with pytest.raises(MissingOrgContext):
        await pg_provider.record_filter_readable("tok-anyone", "org-none", connector_ids=[], filters={},
                                                 time_range=None, ceiling=10)


async def test_a_narrow_filter_over_a_wide_reach_is_complete(store: PgStore) -> None:
    await drivers.check_a_narrow_filter_over_a_wide_reach_is_complete(store, range(4))


async def test_a_narrow_filter_over_inherited_records_is_complete(store: PgStore) -> None:
    await drivers.check_a_narrow_filter_over_inherited_records_is_complete(store)


async def test_narrow_searches_are_complete_on_every_access_path(store: PgStore) -> None:
    await drivers.check_narrow_searches_by_access_path(store)


async def test_a_reach_past_the_walk_bound_is_complete_when_the_search_reads_little(store: PgStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The walk's memory bound (what it holds, never the answer's ceiling) is lowered under the reach: a narrow search still completes, as on the other stores."""
    from app.services.graph_db.postgres import access

    monkeypatch.setattr(access, "WALK_NODE_BOUND", 20)
    await drivers.check_narrow_searches_by_access_path(store, sizes=(26, 40, 61))


async def test_the_open_walk_reads_a_parent_with_more_than_a_page_of_children_whole(
    store: PgStore, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The walk down an app that opens everything (``opens=True``, the whole-app read) pages a parent's children by keyset: with pages of 7 and of 20, the 205 records of
    a space (ids of mixed case and punctuation, so a collation other than the keyset's would skip or repeat children) come back as with the default page."""
    from app.services.graph_db.postgres import access
    from tests.integration.graph_db import restricted_page_support as rp
    from tests.integration.graph_db.record_filter_driver_support import (
        _connectors,
        _path_world,
    )

    w = _path_world("space", 205, set(), 0, mixed_ids=True)
    await store.load(w)
    try:
        with store.scope(rp.ORG):
            (app,) = sorted(await _connectors(store, rp.ORG, rp.MEI, {}, frozenset()))

            async def below(page: int) -> set[str]:
                monkeypatch.setattr(access, "WALK_NODE_BOUND", page)

                async def keep_all(ids: set[str]) -> set[str]:
                    return ids

                return await store.provider._q(lambda tx: access.records_below_app(tx, store.org(rp.ORG), app, set(), opens=True, cap=10_000, keep=keep_all), None)

            whole = await below(100_000)
            assert whole == set(w.records), "the open walk misses records with the default page"
            for page in (7, 20):
                assert await below(page) == whole, f"the open walk with a page of {page} differs from the whole read"
    finally:
        await store.clear(w)


async def test_a_plain_tree_past_the_work_bound_is_complete(store: PgStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rows the walk may read again are bounded, not the first reads: with the bound at 20 (400 rows) a tree of 450 records under a space is read whole, as on the other stores."""
    from app.services.graph_db.postgres import access

    monkeypatch.setattr(access, "WALK_NODE_BOUND", 20)
    await drivers.check_narrow_searches_by_access_path(store, sizes=(450,))


async def test_the_walk_marks_a_child_with_a_second_hierarchy_parent_as_shared(store: PgStore) -> None:
    """``CHILDREN_OPEN_SHARED`` (what the bounded walk charges by): only the child that another node also holds under it is ``shared``; the others of the same parent are not."""
    import os

    import asyncpg

    from app.services.graph_db.postgres import access
    from tests.integration.graph_db import restricted_page_support as rp
    from tests.integration.graph_db.record_filter_driver_support import _path_world

    if not os.environ.get("PG_ADMIN_URL"):
        pytest.skip("PG_ADMIN_URL is not set: the test writes a second parent edge as the administrator")
    w = _path_world("space", 4, set(), 0)
    await store.load(w)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        org = store.org(rp.ORG)
        space = await con.fetchval("SELECT from_id FROM graph.edges WHERE org_id = $1 AND coll = 'nodeRelations' AND from_coll = 'recordGroups' LIMIT 1", org)
        first = await con.fetchval("SELECT min(to_id) FROM graph.edges WHERE org_id = $1 AND coll = 'nodeRelations' AND from_id = $2", org, space)
        await con.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT org_id, coll, from_coll, 'zz-other-group', to_coll, to_id, 'zz-' || ekey, doc FROM graph.edges
            WHERE org_id = $1 AND coll = 'nodeRelations' AND from_id = $2 AND to_id = $3""", org, space, first)
        # another in-edge of a child is not a second hierarchy parent when it is of another relationship type, or of another collection
        others = sorted(r["to_id"] for r in await con.fetch("SELECT to_id FROM graph.edges WHERE org_id = $1 AND coll = 'nodeRelations' AND from_id = $2", org, space))[1:3]
        await con.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT org_id, coll, from_coll, 'zz-other-group', to_coll, to_id, 'zz-type-' || ekey, jsonb_set(doc, '{relationshipType}', '"LINKED_TO"') FROM graph.edges
            WHERE org_id = $1 AND coll = 'nodeRelations' AND from_id = $2 AND to_id = $3""", org, space, others[0])
        await con.execute("""INSERT INTO graph.edges (org_id, coll, from_coll, from_id, to_coll, to_id, ekey, doc)
            SELECT org_id, 'recordLinks', from_coll, 'zz-other-group', to_coll, to_id, 'zz-coll-' || ekey, doc FROM graph.edges
            WHERE org_id = $1 AND coll = 'nodeRelations' AND from_id = $2 AND to_id = $3""", org, space, others[1])
        with store.scope(rp.ORG):
            rows = await store.provider._q(lambda tx: tx.fetch(access.CHILDREN_OPEN_SHARED, org, ["recordGroups"], [space], access._HIER_TYPES, 100), None)
        assert {r["to_id"]: r["shared"] for r in rows if r["to_coll"] == "records"} == {rid: rid == first for rid in {r["to_id"] for r in rows if r["to_coll"] == "records"}}
        assert len(rows) == 4 and sum(r["shared"] for r in rows) == 1
    finally:
        await con.execute("DELETE FROM graph.edges WHERE org_id = $1 AND from_id = 'zz-other-group'", store.org(rp.ORG))
        await con.close()
        await store.clear(w)


async def test_a_reach_wider_than_the_answer_is_complete(store: PgStore) -> None:
    await drivers.check_a_reach_wider_than_the_answer_is_complete(store)


@pytest.mark.parametrize("family", drivers.FAMILIES)
async def test_both_drivers_give_the_same_full_answer(store: PgStore, family: str, monkeypatch: pytest.MonkeyPatch) -> None:
    await drivers.check_drivers_agree(store, family, monkeypatch)


@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_every_kind_driven_from_the_reader_equals_the_deleted_world(
    store: PgStore, spec: oracle.Spec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    await drivers.check_kinds_with_the_reader_driver(store, spec, monkeypatch)


@pytest.mark.parametrize("spec", oracle.SPECS, ids=lambda s: s.name)
async def test_the_delete_unreadable_oracle_holds_with_the_reader_driver(
    store: PgStore, spec: oracle.Spec, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("RECORD_FILTER_DRIVER", "reader")
    spy = drivers.WalkSpy(store, monkeypatch)
    await oracle.assert_oracle(store, spec, "ready", monkeypatch)
    assert spy.complete > 0


@pytest.mark.parametrize("variant", paths.VARIANTS)
async def test_every_access_path_gives_the_same_answer_on_both_drivers(
    store: PgStore, variant: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Group, role, org, user-app relation, app-level, access limits, a creator with only a user-app relation: both
    drivers equal check_access's model and the deleted world, and the walk holds every record check_access admits."""
    print(await paths.check_access_path(store, variant, monkeypatch))
