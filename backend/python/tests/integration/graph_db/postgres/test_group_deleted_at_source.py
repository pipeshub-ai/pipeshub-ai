"""A record group the source deleted, kept only while trashed records still belong to it (``isDeletedAtSource``), on PostgreSQL: kg holds it as deleted, the
access check refuses it on the walk and on kg, and the knowledge hub does not list it. A live group of the same connector is the control.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from .pg_support import new_org
from .test_kg_derivation import ctx, edge, project
from .test_kg_read import flip

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


async def _world(p, org: str) -> None:
    """app1 holds g-live (with r-live) and g-gone (deleted at the source, with r-gone in the trash); u1 is granted both groups."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g-live", "groupName": "Live", "connectorId": "app1", "orgId": org, "isDeletedAtSource": False},
                                    {"_key": "g-gone", "groupName": "Gone", "connectorId": "app1", "orgId": org, "isDeletedAtSource": True}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": "r-live", "recordName": "live", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"},
                                    {"_key": "r-gone", "recordName": "gone", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR",
                                     "isDeleted": True}], "records")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u1@example.com"}], "users")
        await p.batch_create_edges([edge("app1", "apps", g, "recordGroups", relationshipType="PARENT_CHILD") for g in ("g-live", "g-gone")]
                                   + [edge(g, "recordGroups", r, "records", relationshipType="PARENT_CHILD") for g, r in (("g-live", "r-live"), ("g-gone", "r-gone"))],
                                   "nodeRelations")
        await p.batch_create_edges([edge(g, "recordGroups", "app1", "apps") for g in ("g-live", "g-gone")]
                                   + [edge(r, "records", g, "recordGroups") for g, r in (("g-live", "r-live"), ("g-gone", "r-gone"))], "belongsTo")
        await p.batch_create_edges([edge("u1", "users", g, "recordGroups", type="USER", role="READER") for g in ("g-live", "g-gone")], "permission")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")


async def _opens(p, org: str) -> dict:
    with ctx(org):
        checked = await p.check_access("u1", org, node_ids={"g-live", "g-gone"})
        nodes = {g: await p.get_knowledge_hub_node_access(g, "u1", org, ["application/vnd.folder"]) is not None for g in ("g-live", "g-gone")}
    return {"check": set(checked.node_ids), "node access": nodes}


async def test_kg_holds_a_group_deleted_at_the_source_as_deleted(pg_provider) -> None:
    p, org = pg_provider, new_org()
    await _world(p, org)
    await project(p, org, {("apps", "app1"), ("recordGroups", "g-live"), ("recordGroups", "g-gone")})

    async def go(tx) -> dict:
        return {r["id"]: r["deleted"] for r in await tx.fetch("SELECT id, deleted FROM kg.records WHERE org_id = $1 AND id = ANY($2::text[])", org, ["g-live", "g-gone"])}
    with ctx(org):
        assert await p._q(go, None) == {"g-live": False, "g-gone": True}


async def test_the_walks_access_check_refuses_a_group_deleted_at_the_source(pg_provider, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PG_KG_READ", "0")      # the walk's answer, whatever kg holds
    p, org = pg_provider, new_org()
    await _world(p, org)
    assert await _opens(p, org) == {"check": {"g-live"}, "node access": {"g-live": True, "g-gone": False}}


async def test_kg_refuses_and_does_not_list_a_group_deleted_at_the_source(pg_provider, pg_db) -> None:
    p, org = pg_provider, new_org()
    await _world(p, org)
    assert (await flip(pg_db, org))[0] == 1
    assert await _opens(p, org) == {"check": {"g-live"}, "node access": {"g-live": True, "g-gone": False}}
    with ctx(org):
        acc = await p.get_knowledge_hub_access_v3("u1", org)
        kw = {"grantee_ids": acc["grantee_ids"], "gated_app_ids": acc["gated_app_ids"], "grants_by_connector": acc["by_connector"], "user_key": "u1"}
        root = await p.get_knowledge_hub_connector_page_v3("app1", org, limit=50, flatten=False, start_id="app1", start_type="app", filters={}, **kw)
        flat = await p.get_knowledge_hub_connector_page_v3("app1", org, limit=50, flatten=True, start_id="app1", start_type="app", filters={}, **kw)
    assert [r["id"] for r in root["rows"]] == ["g-live"]
    flat_ids = {r["id"] for r in flat["rows"]}
    assert "g-live" in flat_ids and "g-gone" not in flat_ids
