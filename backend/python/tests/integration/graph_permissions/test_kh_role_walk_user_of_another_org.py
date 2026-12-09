"""The record and record-group role walks give a role only to a user of the node's organisation (both graph engines).

A user of organisation B forged into a group of organisation A, or holding a forged direct edge to an organisation A record or record
group, reads no role on them, whatever organisation the request names; a member of organisation A keeps the roles the group and the
direct grant give.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import _node, perm, rec, rg
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

P = "dup-rw-"
OA, OB = f"{P}oa", f"{P}ob"
UA, UB = f"{P}ua", f"{P}ub"                      # a user of org A, a user of org B forged to org A's content
APP = f"{P}app"
GRP = f"{P}grp"                                  # a group of org A holding a record and a record group
R_G, R_D = f"{P}r-g", f"{P}r-d"                  # org-A records: held through the group / through a direct edge
RG_G = f"{P}rg-g"                                # an org-A record group held through the group


def _world() -> tuple[list[dict], list[dict]]:
    n = [_node("Organization", o, with_org=False, name=o, accountType="enterprise", isActive=True) for o in (OA, OB)]
    n += [_node("User", UA, with_org=False, orgId=OA, userId=f"{UA}-m", email="rwa@example.com", fullName="A", isActive=True),
          _node("User", UB, with_org=False, orgId=OB, userId=f"{UB}-m", email="rwb@example.com", fullName="B", isActive=True),
          _node("Group", GRP, with_org=False, orgId=OA, groupName="g", externalGroupId="g", connectorName="ONEDRIVE", connectorId=APP),
          rec(R_G, "rg", connector_id=APP, orgId=OA), rec(R_D, "rd", connector_id=APP, orgId=OA),
          rg(RG_G, RG_G, group_type="DRIVE", connector="ONEDRIVE", connectorId=APP, orgId=OA)]
    e = [perm(UA, GRP, role="WRITER"), perm(UB, GRP, role="WRITER"),
         perm(GRP, R_G, grant_type="GROUP", role="WRITER"), perm(GRP, RG_G, grant_type="GROUP", role="READER"),
         perm(UA, R_D, role="OWNER"), perm(UB, R_D, role="WRITER")]
    return n, e


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    store.name = request.param
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _role(be, kind: str, node_id: str, user: str) -> list:
    if isinstance(be, _Neo4j):
        call = be.provider._get_permission_role_cypher(kind, "node", "u")
        label = {"record": "Record", "recordGroup": "RecordGroup"}[kind]
        rows = await be.provider.client.execute_query(
            f"MATCH (node:{label} {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": user, "org_id": OA})
        return [r["permission_role"] for r in rows if r.get("permission_role")]
    coll = {"record": "records", "recordGroup": "recordGroups"}[kind]
    frag = be.provider._get_permission_role_aql(kind, "node", "u")
    rows = await be._aql(f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {frag} RETURN permission_role",
                         {"node": f"{coll}/{node_id}", "user": user})
    return [r for row in rows for r in (row if isinstance(row, list) else [row]) if r]


@pytest.mark.parametrize(("kind", "node"), [("record", R_G), ("record", R_D), ("recordGroup", RG_G)])
async def test_a_user_of_another_org_reads_no_role(be, kind: str, node: str) -> None:
    assert await _role(be, kind, node, UB) == []


@pytest.mark.parametrize(("kind", "node", "role"), [("record", R_G, "WRITER"), ("record", R_D, "OWNER"), ("recordGroup", RG_G, "READER")])
async def test_a_member_of_the_org_keeps_its_role(be, kind: str, node: str, role: str) -> None:
    assert await _role(be, kind, node, UA) == [role]
