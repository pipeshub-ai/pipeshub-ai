"""A team of another org gives a user nothing on a collection, in search, or in the app sets, on PostgreSQL (the twin of
``graph_permissions/test_*_org_scope.py``), and the grant writer writes no edge for it.

Rows carry their org and every read binds it, so a team written under org B is not seen from org A even when org A's user holds an edge to
the team's id. These are pins: they pass today by design and must keep passing. Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .pg_support import new_org
from .test_access import World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def two_orgs(pg_provider, pg_db, org_ctx) -> AsyncIterator[tuple[World, World]]:
    a, b = new_org(), new_org()
    with org_ctx(a):
        await a_world(pg_provider, a)
    with org_ctx(b):
        wb = World(pg_provider, b)
        await wb.nodes("teams", {"_key": "tb"})
        await wb.nodes("apps", {"_key": "b-kb", "name": "b kb", "type": "KB", "scope": "personal"},
                       *({"_key": k, "name": k, "type": "KB", "scope": "personal"} for k in ("kb-forged", "kb-mix")),
                       {"_key": "a-forged", "name": "a-forged", "type": "ONEDRIVE", "scope": "team"})
        await wb.edge("permission", ("teams", "tb"), ("apps", "b-kb"), type="TEAM", role="WRITER")
        await wb.edge("permission", ("teams", "tb"), ("apps", "kb-forged"), type="TEAM", role="WRITER")
        await wb.edge("permission", ("teams", "tb"), ("apps", "kb-mix"), type="TEAM", role="WRITER")
        await wb.edge("userAppRelation", ("teams", "tb"), ("apps", "a-forged"))
    yield World(pg_provider, a), World(pg_provider, b)
    for org in (a, b):
        with org_ctx(org):
            await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def a_world(p, org: str) -> None:
    """Org A: a user in its own team ``ta`` and forged into org B's ``tb``; collections held by ``ta`` and, in org B's rows, by ``tb``."""
    w = World(p, org)
    await w.nodes("users", {"_key": "u", "userId": "m", "email": "u@example.com"})
    await w.nodes("teams", {"_key": "ta"}, {"_key": "ta2"})
    for kb in ("kb-forged", "kb-mix", "kb-w"):
        await w.nodes("apps", {"_key": kb, "name": kb, "type": "KB", "scope": "personal"})
    await w.nodes("apps", {"_key": "a-ok", "name": "a-ok", "type": "ONEDRIVE", "scope": "team"}, {"_key": "a-forged", "name": "a-forged", "type": "ONEDRIVE", "scope": "team"})
    await w.nodes("records", {"_key": "rec-km", "connectorId": "kb-mix", "recordName": "km", "origin": "UPLOAD", "virtualRecordId": "rec-km-v", "indexingStatus": "COMPLETED"},
                  {"_key": "rec-kf", "connectorId": "kb-forged", "recordName": "kf", "origin": "UPLOAD", "virtualRecordId": "rec-kf-v", "indexingStatus": "COMPLETED"})
    await w.edge("permission", ("users", "u"), ("teams", "ta"), type="USER", role="READER")
    await w.edge("permission", ("users", "u"), ("teams", "tb"), type="USER", role="OWNER")          # the forged membership
    await w.edge("permission", ("teams", "ta"), ("apps", "kb-mix"), type="TEAM", role="READER")
    await w.edge("userAppRelation", ("teams", "ta"), ("apps", "a-ok"))
    await w.edge("belongsTo", ("records", "rec-km"), ("apps", "kb-mix"))
    await w.edge("belongsTo", ("records", "rec-kf"), ("apps", "kb-forged"))


async def test_the_kb_role_ignores_a_team_of_another_org(two_orgs, org_ctx) -> None:
    a, _ = two_orgs
    with org_ctx(a.org):
        assert await a.p.get_user_kb_permission("kb-forged", "u") is None
        assert await a.p.get_user_kb_permission("b-kb", "u") is None
        assert await a.p.get_user_kb_permission("kb-mix", "u") == "READER"


async def test_search_leaves_out_a_foreign_teams_collection(two_orgs, org_ctx) -> None:
    a, _ = two_orgs
    with org_ctx(a.org):
        got = set(await a.p.get_accessible_virtual_record_ids("m", a.org))
    assert "rec-km-v" in got and "rec-kf-v" not in got


async def test_the_app_sets_leave_out_a_foreign_teams_apps(two_orgs, org_ctx) -> None:
    a, _ = two_orgs
    with org_ctx(a.org):
        assert sorted(await a.p.get_user_app_ids("u")) == ["a-ok"]
        ctx = await a.p.get_entity_access_context("m", a.org)
    assert {x["id"] for x in ctx["apps"]} == {"a-ok", "kb-mix"}


async def test_the_grant_writer_writes_no_edge_for_a_team_of_another_org(two_orgs, org_ctx, pg_db) -> None:
    a, _ = two_orgs
    with org_ctx(a.org):
        result = await a.p.create_kb_permissions("kb-w", "u", [], ["tb", "no-such-team", "ta2"], "READER")
        rows = await pg_db.run(lambda tx: tx.fetch(
            "SELECT from_id FROM graph.edges WHERE org_id = $1 AND to_id = 'kb-w' AND from_coll = 'teams'", a.org))
    assert result["grantedTeams"] == ["ta2"] and result["grantedCount"] == 1, result
    assert sorted(r["from_id"] for r in rows) == ["ta2"]


async def test_the_org_asked_for_is_the_org_the_read_is_bound_to(two_orgs, org_ctx) -> None:
    """``org_id`` is the request's org: asked for another org than the bound one, the answer is nothing (the read never leaves its own)."""
    a, b = two_orgs
    with org_ctx(a.org):
        assert await a.p.get_user_kb_permission("kb-mix", "u", org_id=a.org) == "READER"
        assert await a.p.get_user_kb_permission("kb-mix", "u", org_id=b.org) is None
        assert await a.p.get_user_app_ids("u", org_id=a.org) == ["a-ok"]
        assert await a.p.get_user_app_ids("u", org_id=b.org) == []


async def test_the_collection_list_roles_ignore_a_team_of_another_org(two_orgs, org_ctx) -> None:
    a, _ = two_orgs
    with org_ctx(a.org):
        kbs = (await a.p.list_user_knowledge_bases("u", a.org, 0, 100))[0]
    roles = {kb["id"]: kb["userRole"] for kb in kbs}
    assert roles == {"kb-mix": "READER"}
