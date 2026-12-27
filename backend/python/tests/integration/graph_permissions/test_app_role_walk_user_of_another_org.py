"""The app role walk gives a role only to a user of the app's organisation (both graph engines).

A user of organisation B, or a user that stores no organisation (empty or absent), holding a forged direct grant, a connector relation, a membership of an organisation A team that holds the app,
or a team grant on an organisation A app reads no role on it; a user of organisation A keeps the roles those same edges give. The
organisation of an app that carries no stamp is the one linked to it, and an app with none reads no role for anyone.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import _node, app, perm, user_app
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

P = "dup-aw-"
OA, OB = f"{P}oa", f"{P}ob"
UA, UB, UE = f"{P}ua", f"{P}ub", f"{P}ue"        # a user of org A, a user of org B, a user whose org is empty
UN = f"{P}un"                                    # a user node that stores no org at all
TA = f"{P}ta"                                    # a team of org A holding the connectors and the collection
CONN_D, CONN_T, CONN_R = f"{P}conn-d", f"{P}conn-t", f"{P}conn-r"   # connectors of org A: direct grant / team relation / own relation
KB_T = f"{P}kb-t"                                # a collection of org A shared with TA by a team grant
CONN_U = f"{P}conn-u"                            # an unstamped connector linked to org A
CONN_N = f"{P}conn-n"                            # an unstamped connector linked to no org


def _world() -> tuple[list[dict], list[dict]]:
    n = [_node("Organization", o, with_org=False, name=o, accountType="enterprise", isActive=True) for o in (OA, OB)]
    n += [_node("User", UA, with_org=False, orgId=OA, userId=f"{UA}-m", email="awa@example.com", fullName="A", isActive=True),
          _node("User", UB, with_org=False, orgId=OB, userId=f"{UB}-m", email="awb@example.com", fullName="B", isActive=True),
          _node("User", UE, with_org=False, orgId="", userId=f"{UE}-m", email="awe@example.com", fullName="E", isActive=True),
          _node("User", UN, with_org=False, userId=f"{UN}-m", email="awn@example.com", fullName="N", isActive=True),
          _node("Teams", TA, with_org=False, orgId=OA, name="ta")]
    n += [app(a, a, connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=OA) for a in (CONN_D, CONN_T, CONN_R)]
    n += [app(KB_T, KB_T, connector="KB", app_group="Local Storage", scope="personal", orgId=OA)]
    n += [_node("App", a, with_org=False, name=a, type="ONEDRIVE", appGroup="OneDrive", scope="team", isActive=True, createdAtTimestamp=1)
          for a in (CONN_U, CONN_N)]
    link = {"type": "ORG_APP_RELATION", "from": OA, "to": CONN_U, "props": {"createdAtTimestamp": 1}}
    e = [link, perm(UA, TA, role="READER"), perm(UB, TA, role="OWNER"), perm(UE, TA, role="OWNER"), perm(UN, TA, role="OWNER")]
    e += [perm(UA, CONN_D, role="WRITER"), perm(UB, CONN_D, role="WRITER"), perm(UE, CONN_D, role="WRITER"), perm(UN, CONN_D, role="WRITER")]
    e += [user_app(TA, CONN_T), user_app(UA, CONN_R), user_app(UB, CONN_R), user_app(UB, CONN_T), user_app(UE, CONN_R), user_app(UN, CONN_R), user_app(UN, CONN_T)]
    e += [perm(TA, KB_T, grant_type="TEAM", role="WRITER")]
    e += [user_app(UA, CONN_U), user_app(UA, CONN_N), user_app(UB, CONN_U), user_app(UB, CONN_N)]
    return n, e


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    store.name = request.param
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _role(be, node_id: str, user: str) -> list:
    if isinstance(be, _Neo4j):
        call = be.provider._get_permission_role_cypher("app", "node", "u")
        rows = await be.provider.client.execute_query(
            f"MATCH (node:App {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": user})
        return [r["permission_role"] for r in rows if r.get("permission_role")]
    frag = be.provider._get_permission_role_aql("app", "node", "u")
    rows = await be._aql(f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {frag} RETURN permission_role",
                         {"node": f"apps/{node_id}", "user": user})
    return [r for row in rows for r in (row if isinstance(row, list) else [row]) if r]


@pytest.mark.parametrize("node", [CONN_D, CONN_T, CONN_R, KB_T])
@pytest.mark.parametrize("user", [UB, UE, UN], ids=["org_b_user", "empty_org_user", "no_org_user"])
async def test_a_user_of_another_org_or_of_none_reads_no_role(be, node: str, user: str) -> None:
    assert await _role(be, node, user) == []


@pytest.mark.parametrize(("node", "role"), [(CONN_D, "WRITER"), (CONN_T, "READER"), (CONN_R, "READER"), (KB_T, "WRITER")])
async def test_a_member_of_the_org_keeps_its_role(be, node: str, role: str) -> None:
    assert await _role(be, node, UA) == [role]


async def test_an_unstamped_app_is_of_the_org_linked_to_it(be) -> None:
    assert await _role(be, CONN_U, UA) == ["READER"]
    assert await _role(be, CONN_U, UB) == []


async def test_an_unstamped_app_linked_to_no_org_gives_no_role(be) -> None:
    assert await _role(be, CONN_N, UA) == []
