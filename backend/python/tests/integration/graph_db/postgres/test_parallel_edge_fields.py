"""An edge field ``PARALLEL_EDGE_FIELDS`` (``app/services/graph_db/postgres/base.py``) names for a collection keeps the edge in a row of its own beside the pair's plain edge,
on a real database: a write of the plain edge (a sync rewriting a user's link to an app) never replaces it, and a delete of the pair takes both.
With none named, a pair holds one edge and the last write wins.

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
        await pg_provider.batch_upsert_nodes([{"_key": "u1", "userId": "u1-m", "email": "u1@example.com"}], "users")
        await pg_provider.batch_upsert_nodes([{"_key": "a1", "name": "A", "type": "DRIVE"}], "apps")
    yield o
    with org_ctx(o):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


async def _rows(pg_db, org: str) -> list[tuple[str, str | None]]:
    rows = await pg_db.run(lambda tx: tx.fetch("""SELECT ekey, doc->>'syncState' AS s FROM graph.edges WHERE org_id = $1 AND coll = $2
        AND from_id = 'u1' AND to_id = 'a1' ORDER BY ekey""", org, _UAR))
    return [(r["ekey"], r["s"]) for r in rows]


async def test_with_no_field_named_a_pair_holds_one_edge_and_the_last_write_wins(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    monkeypatch.setattr(base, "PARALLEL_EDGE_FIELDS", {})
    with org_ctx(org):
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "NOT_STARTED", "lastSyncUpdate": 1, "pinned": True}], _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 2}], _UAR)
        assert await _rows(pg_db, org) == [("", "COMPLETED")]


async def test_a_named_field_keeps_its_edge_beside_the_plain_one(pg_provider, pg_db, org, org_ctx, monkeypatch) -> None:
    monkeypatch.setattr(base, "PARALLEL_EDGE_FIELDS", {_UAR: ("pinned",)})
    with org_ctx(org):
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "COMPLETED", "lastSyncUpdate": 1, "pinned": True}], _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "NOT_STARTED", "lastSyncUpdate": 2}], _UAR)
        await pg_provider.batch_create_edges([{**_PAIR, "syncState": "IN_PROGRESS", "lastSyncUpdate": 3, "pinned": False}], _UAR)   # unset: the plain edge
        assert await _rows(pg_db, org) == [("", "IN_PROGRESS"), ("pinned", "COMPLETED")]
        assert (await pg_provider.get_edge("u1", "users", "a1", "apps", _UAR))["syncState"] == "IN_PROGRESS"     # the plain edge first
        assert sorted(e.get("pinned") is True for e in await pg_provider.get_edges_to_node("apps/a1", _UAR)) == [False, True]
        assert await pg_provider.delete_edge("u1", "users", "a1", "apps", _UAR) is True     # a delete of the pair takes both
        assert await _rows(pg_db, org) == []
