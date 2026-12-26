"""``get_user_team_roles`` on a real Neo4j and a real ArangoDB: the same cases the PostgreSQL test in
``postgres/test_connectors_teams.py`` pins. A user's teams of the org with their role, by team key; a user in
no team gets none; another org's team is never returned.

Runs in backend-matrix on both graph jobs. Environment: NEO4J_IT_URI, NEO4J_IT_PASSWORD, ARANGO_IT_URL,
ARANGO_IT_PASSWORD.
"""

from __future__ import annotations

import contextlib
import logging
import uuid
from typing import TYPE_CHECKING

import pytest

from tests.integration.real_graph import (
    backend_unavailable,
    connect_arango,
    connect_neo4j,
    write_org,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ARANGO_DB = "user_team_roles_it"
logger = logging.getLogger("user-team-roles-it")


@pytest.fixture(params=["neo4j", "arango"])
async def graph(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[IGraphDBProvider]:
    try:
        g = await (connect_neo4j(logger, monkeypatch) if request.param == "neo4j" else connect_arango(logger, ARANGO_DB))
    except Exception as exc:
        backend_unavailable(request.param, exc)
    yield g
    disconnect = getattr(g, "disconnect", None)
    if disconnect is not None:
        await disconnect()


def _perm(user: str, team: str, role: str) -> dict:
    return {"from_id": user, "from_collection": "users", "to_id": team, "to_collection": "teams", "type": "USER", "role": role,
            "createdAtTimestamp": 1, "updatedAtTimestamp": 1}


async def test_a_users_team_roles_are_the_teams_of_the_org_they_are_in_with_their_role(graph: IGraphDBProvider) -> None:
    run = uuid.uuid4().hex[:10]
    org, other = f"org-utr-{run}", f"other-utr-{run}"
    me, ann, nobody = f"me-{run}", f"ann-{run}", f"nobody-{run}"
    t1, t2, t3, tx = (f"{n}-{run}" for n in ("t1", "t2", "t3", "tx"))
    try:
        for o in (org, other):
            await write_org(graph, o)
        assert await graph.batch_upsert_nodes([{"_key": k, "userId": f"uid-{k}", "orgId": org, "email": f"{k}@example.com", "isActive": True} for k in (me, ann, nobody)], "users")
        assert await graph.batch_upsert_nodes([{"_key": t, "name": t, "orgId": org, "createdAtTimestamp": 1} for t in (t1, t2, t3)]
                                              + [{"_key": tx, "name": tx, "orgId": other, "createdAtTimestamp": 1}], "teams")
        assert await graph.batch_create_edges([_perm(me, t2, "OWNER"), _perm(me, t1, "READER"), _perm(ann, t3, "OWNER"), _perm(me, tx, "OWNER")], "permission")
        assert await graph.get_user_team_roles(me, org) == [{"teamId": t1, "role": "READER"}, {"teamId": t2, "role": "OWNER"}]
        assert await graph.get_user_team_roles(nobody, org) == []
        assert await graph.get_user_team_roles(me, other) == [{"teamId": tx, "role": "OWNER"}]      # the org asked for decides, never another's
    finally:
        for keys, coll in (([me, ann, nobody], "users"), ([t1, t2, t3, tx], "teams"), ([org, other], "organizations")):
            with contextlib.suppress(Exception):
                await graph.delete_nodes_and_edges(keys, coll)
