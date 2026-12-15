"""A team of another org gives a user nothing on an app, on PostgreSQL (the twin of ``graph_permissions/test_kh_root_app_role_isolation.py``).

Rows carry their org and every read of the role walk binds it, so a team, a relation or a grant written under org B is not
seen from org A even when org A's user holds an edge to the team's id. Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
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
    yield World(pg_provider, a), World(pg_provider, b)
    for org in (a, b):
        with org_ctx(org):
            await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
            await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.mark.parametrize("kb", [False, True], ids=["connector", "collection"])
async def test_a_team_of_another_org_gives_no_row_and_no_role(two_orgs, org_ctx, kb: bool) -> None:
    a, b = two_orgs
    app_type = "KB" if kb else "ONEDRIVE"
    with org_ctx(a.org):
        await a.nodes("users", {"_key": "u", "userId": "m", "email": "u@example.com"})
        await a.nodes("apps", {"_key": "app", "name": "app", "type": app_type, "scope": "team"})
        await a.edge("permission", ("users", "u"), ("teams", "tb"), type="USER", role="WRITER")      # the forged membership
    with org_ctx(b.org):
        await b.nodes("teams", {"_key": "tb"})
        await b.nodes("apps", {"_key": "app", "name": "app", "type": app_type, "scope": "team"})
        if kb:
            await b.edge("permission", ("teams", "tb"), ("apps", "app"), type="TEAM", role="WRITER")
        else:
            await b.edge("userAppRelation", ("teams", "tb"), ("apps", "app"))
    with org_ctx(a.org):
        gate = await a.p.get_knowledge_hub_access_context_v2("u", a.org)
        assert "app" not in gate["gated_app_ids"]
        root = (await a.p.get_knowledge_hub_root_nodes_v2("u", a.org, ["app"], 50))["partitions"][0]
        assert [r["userRole"] for r in root["rows"]] in ([], [None])


@pytest.mark.parametrize("kb", [False, True], ids=["connector", "collection"])
async def test_a_same_org_and_a_foreign_team_list_the_app_once_with_the_same_org_role(two_orgs, org_ctx, kb: bool) -> None:
    a, b = two_orgs
    app_type = "KB" if kb else "ONEDRIVE"
    with org_ctx(a.org):
        await a.nodes("users", {"_key": "u", "userId": "m", "email": "u@example.com"})
        await a.nodes("apps", {"_key": "app", "name": "app", "type": app_type, "scope": "team"}, )
        await a.nodes("teams", {"_key": "ta"})
        await a.edge("permission", ("users", "u"), ("teams", "ta"), type="USER", role="READER")
        await a.edge("permission", ("users", "u"), ("teams", "tb"), type="USER", role="WRITER")
        if kb:
            await a.edge("permission", ("teams", "ta"), ("apps", "app"), type="TEAM", role="READER")
        else:
            await a.edge("userAppRelation", ("teams", "ta"), ("apps", "app"))
    with org_ctx(b.org):
        await b.nodes("teams", {"_key": "tb"})
        await b.edge("permission", ("teams", "tb"), ("apps", "app"), type="TEAM", role="WRITER")
    with org_ctx(a.org):
        root = (await a.p.get_knowledge_hub_root_nodes_v2("u", a.org, ["app"], 50))["partitions"][0]
        assert [(r["id"], r["userRole"]) for r in root["rows"]] == [("app", "READER")]
