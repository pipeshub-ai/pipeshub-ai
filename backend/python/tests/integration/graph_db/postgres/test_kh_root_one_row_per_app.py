"""The Knowledge Hub root on PostgreSQL lists each app once, with the role a single path gives, however many paths reach it.

The twin of ``graph_permissions/test_kh_root_one_row_per_app.py`` (same cases, same expected roles) against a real
database: the role is worked out once per app from the paths found, and the app list is read by id, so a user in two
teams that hold one connector sees it once. Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_permissions.test_kh_root_one_row_per_app import (
    ADMIN_CASES,
    CASES,
    Case,
)

from .pg_support import new_org, statements
from .test_access import World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture
async def world(pg_provider, pg_db, org_ctx) -> AsyncIterator[World]:
    org = new_org()
    with org_ctx(org):
        yield World(pg_provider, org)
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


async def _seed(w: World, c: Case) -> tuple[str, str]:
    user, app = f"{c.id}-u", f"{c.id}-app"
    await w.nodes("users", {"_key": user, "userId": f"{c.id}-m", "email": f"{c.id}@example.com", **({"role": "ADMIN"} if c.admin else {})})
    await w.nodes("apps", {"_key": app, "name": c.id, "type": "KB" if c.kb else "ONEDRIVE", "scope": "personal" if c.kb else c.scope,
                           **({"createdBy": f"{c.id}-m"} if c.creator else {})})
    if c.own:
        await w.edge("userAppRelation", ("users", user), ("apps", app))
    if c.linked:
        await w.nodes("users", {"_key": f"{c.id}-su", "email": f"{c.id}-su@example.com"})
        await w.edge("authenticatedAs", ("users", user), ("users", f"{c.id}-su"), connectorId=app)
    for i in range(c.team_paths):
        await w.nodes("teams", {"_key": f"{c.id}-t{i}"})
        await w.edge("permission", ("users", user), ("teams", f"{c.id}-t{i}"), type="USER", role="READER")
        await w.edge("userAppRelation", ("teams", f"{c.id}-t{i}"), ("apps", app))
    for i, (member_role, grant_role) in enumerate(c.kb_teams):
        await w.nodes("teams", {"_key": f"{c.id}-g{i}"})
        await w.edge("permission", ("users", user), ("teams", f"{c.id}-g{i}"), type="USER", role=member_role)
        await w.edge("permission", ("teams", f"{c.id}-g{i}"), ("apps", app), type="TEAM", role=grant_role)
    for i in range(c.stranger_teams):
        await w.nodes("teams", {"_key": f"{c.id}-s{i}"})
        if c.kb:
            await w.edge("permission", ("teams", f"{c.id}-s{i}"), ("apps", app), type="TEAM", role="READER")
        else:
            await w.edge("userAppRelation", ("teams", f"{c.id}-s{i}"), ("apps", app))
    for role in c.direct:
        await w.edge("permission", ("users", user), ("apps", app), type="USER", role=role)
    return user, app


# PostgreSQL keeps one edge per (user, app, collection): a second direct grant replaces the first, so the cases with two direct edges
# cannot exist there; the highest-wins rule for several grants is pinned on its own in tests/unit/services/graph_db/test_pg_direct_app_role.py.
@pytest.mark.parametrize("case", [c for c in [*CASES, *ADMIN_CASES] if len(c.direct) < 2], ids=lambda c: c.id)
async def test_the_root_lists_the_app_once_with_the_single_path_role(world: World, case: Case) -> None:
    user, app = await _seed(world, case)
    result = await world.p.get_knowledge_hub_root_nodes_v2(user, world.org, [app, app], 50)
    root = result["partitions"][0]
    assert [r["id"] for r in root["rows"]] == [app]
    assert root["rows"][0]["userRole"] == case.expected
    assert root["total"] == 1


async def test_the_root_reads_the_roles_on_all_its_apps_at_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A page of twelve connectors takes as many statements as one of two: read per app, an administrator's root took one round trip and more for each of 82."""
    user, apps = "many-u", [f"many-app-{i:02d}" for i in range(12)]
    await world.nodes("users", {"_key": user, "userId": "many-m", "email": "many@example.com"})
    await world.nodes("teams", {"_key": "many-t"})
    await world.edge("permission", ("users", user), ("teams", "many-t"), type="USER", role="READER")
    for i, app in enumerate(apps):
        await world.nodes("apps", {"_key": app, "name": app, "type": "ONEDRIVE", "scope": "team"})
        await world.edge("userAppRelation", ("users", user) if i % 2 else ("teams", "many-t"), ("apps", app))
    took = []
    for n in (2, 12):
        with statements(monkeypatch) as seen:
            rows = (await world.p.get_knowledge_hub_root_nodes_v2(user, world.org, apps[:n], 50))["partitions"][0]["rows"]
        assert [r["id"] for r in rows] == apps[:n] and all(r["userRole"] for r in rows)
        took.append(dict(seen))
    assert took[0] == took[1]


async def test_paging_counts_each_app_once_and_loses_none(world: World) -> None:
    """N apps with two or three team paths each, a page of N-1: total N, N-1 apps then the one left."""
    n = 4
    user = "page-u"
    await world.nodes("users", {"_key": user, "userId": "page-m", "email": "page@example.com"})
    apps = [f"page-app-{i}" for i in range(n)]
    for i, app in enumerate(apps):
        await world.nodes("apps", {"_key": app, "name": f"Connector {i}", "type": "ONEDRIVE", "scope": "team"})
        for t in range(2 + i % 2):
            team = f"{app}-t{t}"
            await world.nodes("teams", {"_key": team})
            await world.edge("permission", ("users", user), ("teams", team), type="USER", role="READER")
            await world.edge("userAppRelation", ("teams", team), ("apps", app))
    first = (await world.p.get_knowledge_hub_root_nodes_v2(user, world.org, apps, n - 1))["partitions"][0]
    assert first["total"] == n and [r["id"] for r in first["rows"]] == apps[:n - 1] and first["hasMore"] is True
    last = first["rows"][-1]
    after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
    second = (await world.p.get_knowledge_hub_root_nodes_v2(user, world.org, apps, n - 1, after=after))["partitions"][0]
    assert [r["id"] for r in second["rows"]] == apps[n - 1:] and second["hasMore"] is False
