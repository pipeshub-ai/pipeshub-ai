"""An edge field ``PARALLEL_EDGE_FIELDS`` (``app/services/graph_db/postgres/base.py``) names for a collection keeps the edge in a row of its own
beside the pair's plain edge, on a real database: a write of the plain edge (a sync rewriting a user's link to an app) never replaces it, the
pair's single-row readers and writers see the plain row only, a delete of the pair takes both, and the gate can be told that such a row opens
nothing. With none named, a pair holds one edge and the last write wins. The fields are named as a module that keeps such edges names them:
``PARALLEL_EDGE_FIELDS[coll] = (...)``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.postgres import base
from tests.integration.graph_db.postgres.pg_support import new_org

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

_UAR = "userAppRelation"
_PAIR = {"from_collection": "users", "from_id": "u1", "to_collection": "apps", "to_id": "a1"}


@pytest.fixture
async def org(pg_provider, pg_db, org_ctx, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[str]:
    monkeypatch.setenv("GRAPH_SCHEMA_ENFORCEMENT", "off")
    o = new_org()
    with org_ctx(o):
        await pg_provider.batch_upsert_nodes([{"_key": "u1", "userId": "u1-m", "email": "u1@example.com", "fullName": "Una", "orgId": o}], "users")
        await pg_provider.batch_upsert_nodes([{"_key": "a1", "name": "A", "type": "DRIVE", "orgId": o}], "apps")
        await pg_provider.batch_upsert_nodes([{"_key": o, "name": "Org"}], "organizations")
        await pg_provider.batch_create_edges([{"from_collection": "users", "from_id": "u1", "to_collection": "organizations", "to_id": o,
                                               "entityType": "ORGANIZATION"}], "belongsTo")
    yield o
    with org_ctx(o):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


@pytest.fixture
def pinned(monkeypatch: pytest.MonkeyPatch) -> None:
    """``pinned`` keys a user-app edge of its own, named as a module that keeps such edges names it."""
    monkeypatch.setitem(base.PARALLEL_EDGE_FIELDS, _UAR, ("pinned",))


async def _rows(pg_db, org: str) -> list[tuple[str, str | None]]:
    rows = await pg_db.run(lambda tx: tx.fetch("""SELECT ekey, doc->>'syncState' AS s FROM graph.edges WHERE org_id = $1 AND coll = $2
        AND from_id = 'u1' AND to_id = 'a1' ORDER BY ekey""", org, _UAR))
    return [(r["ekey"], r["s"]) for r in rows]


@pytest.mark.parametrize("fill", ["setitem", "setdefault", "update", "ior"])
@pytest.mark.parametrize("coll", ["nodeRelations", "permission", "authenticatedAs", "entityRelations"])
async def test_a_collection_with_keys_of_its_own_is_refused_when_its_key_is_read(pg_provider, org, org_ctx, monkeypatch, coll, fill) -> None:
    """However the registry was filled, a field named for a collection whose edges have keys of their own (a hierarchy edge is its pair's
    plain row) fails the key read and the write, instead of moving the edge out of the reach of the pair's readers."""
    registry: dict = dict(base.PARALLEL_EDGE_FIELDS)
    monkeypatch.setattr(base, "PARALLEL_EDGE_FIELDS", registry)
    if fill == "setitem":
        registry[coll] = ("pinned",)
    elif fill == "setdefault":
        registry.setdefault(coll, ("pinned",))
    elif fill == "update":
        registry.update({coll: ("pinned",)})
    else:
        registry |= {coll: ("pinned",)}
    with pytest.raises(ValueError, match="keys of their own"):
        base._ekey(coll, {"relationshipType": "PARENT_CHILD", "type": "USER", "pinned": True})
    with org_ctx(org), pytest.raises(ValueError, match="keys of their own"):
        await pg_provider.batch_create_edges([{"from_collection": "records", "from_id": "r1", "to_collection": "records", "to_id": "r2",
                                               "relationshipType": "PARENT_CHILD", "type": "USER", "pinned": True}], coll)


async def test_with_no_field_named_a_pair_holds_one_edge_and_the_last_write_wins(pg_provider, pg_db, org, org_ctx) -> None:
    with org_ctx(org):
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "NOT_STARTED", "lastSyncUpdate": 1, "pinned": True}], _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 2}], _UAR)
        assert await _rows(pg_db, org) == [("", "COMPLETED")]


async def test_a_named_field_keeps_its_edge_beside_the_plain_one(pg_provider, pg_db, org, org_ctx, pinned) -> None:
    with org_ctx(org):
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 1, "pinned": True}], _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "NOT_STARTED", "lastSyncUpdate": 2}], _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "IN_PROGRESS", "lastSyncUpdate": 3, "pinned": False}], _UAR)   # unset: the plain edge
        assert await _rows(pg_db, org) == [("", "IN_PROGRESS"), ("pinned", "COMPLETED")]
        assert (await pg_provider.get_edge("u1", "users", "a1", "apps", _UAR))["syncState"] == "IN_PROGRESS"     # the plain edge first
        assert sorted(e.get("pinned") is True for e in await pg_provider.get_edges_to_node("apps/a1", _UAR)) == [False, True]
        assert await pg_provider.delete_edge("u1", "users", "a1", "apps", _UAR) is True     # a delete of the pair takes both
        assert await _rows(pg_db, org) == []


async def test_the_pairs_single_row_readers_and_writers_see_the_plain_row_only(pg_provider, pg_db, org, org_ctx, pinned) -> None:
    """A marked row sorts first (its key is not empty) and carries its own source id: none of these may read it or write it."""
    with org_ctx(org):
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 1, "sourceUserId": "s-plain"},
                                              {**_PAIR, "syncState": "PAUSED", "lastSyncUpdate": 1, "sourceUserId": "s-marked", "pinned": True}], _UAR)
        assert (await pg_provider.get_user_sync_state("u1@example.com", "A", org_id=org))["syncState"] == "COMPLETED"
        await pg_provider.update_user_sync_state("u1@example.com", "IN_PROGRESS", "A", org_id=org)
        assert await _rows(pg_db, org) == [("", "IN_PROGRESS"), ("pinned", "PAUSED")]          # the marked row is not written
        assert [u["sourceUserId"] for u in await pg_provider.get_app_users(org, "a1", raise_on_error=True)] == ["s-plain"]
        assert [u["sourceUserId"] for u in await pg_provider.get_app_user_links(org, "a1")] == ["s-plain"]
        assert (await pg_provider.get_app_user_by_email("u1@example.com", "a1")).source_user_id == "s-plain"
        assert await pg_provider.get_user_by_source_id("s-marked", "a1") is None
        assert (await pg_provider.get_user_by_source_id("s-plain", "a1", raise_on_error=True)).id == "u1"
        await pg_provider.delete_edges_to("a1", "apps", _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "PAUSED", "lastSyncUpdate": 1, "pinned": True}], _UAR)
        assert await pg_provider.get_edge("u1", "users", "a1", "apps", _UAR) is None          # a marked row alone is not the pair's edge


async def test_a_user_app_row_whose_key_the_provider_closes_opens_no_gate(pg_provider, org, org_ctx, monkeypatch, pinned) -> None:
    """``_gate_closed_edge_keys`` names user-app rows that do not open the connector gate; none by default, so every row opens it."""
    with org_ctx(org):
        await pg_provider.batch_upsert_nodes([{"_key": "a2", "name": "B", "type": "DRIVE", "orgId": org}], "apps")
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 1, "pinned": True},
                                              {**_PAIR, "to_id": "a2", "syncState": "COMPLETED", "lastSyncUpdate": 1}], _UAR)

        async def gated() -> list[str]:
            return sorted((await pg_provider.get_knowledge_hub_access_context_v2("u1", org))["gated_app_ids"])
        assert await gated() == ["a1", "a2"]
        monkeypatch.setattr(type(pg_provider), "_gate_closed_edge_keys", staticmethod(lambda: ("pinned",)))
        assert await gated() == ["a2"]                                  # a1 is reached by its pinned row only
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 2}], _UAR)
        assert await gated() == ["a1", "a2"]                            # a plain row of the pair still opens it
