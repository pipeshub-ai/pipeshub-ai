"""A group or role that stores no organisation counts when its connector is of the request's organisation, also when that connector is
itself unstamped and linked to the organisation alone by the org relation: the record and record-group role walks and the record groups
of the entity access context (both graph engines). A group of a connector linked to another organisation still counts for nothing.

Written by QA (G-02 round 4) from a probe that found these grants dropped (a same-org regression against main, where they counted).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import _node, perm, rec, rg, user_app
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

P = "dup-ugu-"
OA, OB = f"{P}oa", f"{P}ob"
UA, UA_M = f"{P}ua", f"{P}ua-m"
TA = f"{P}ta"
U, UBL = f"{P}u", f"{P}ubl"                      # unstamped connectors linked to org A / to org B
GU, GUB = f"{P}gu", f"{P}gub"                    # unstamped groups of U / of UBL
R_U, R_UB = f"{P}r-u", f"{P}r-ub"                # org-A records of U: WRITER through GU / GUB, READER through the team
RG_U, RG_UB = f"{P}rg-u", f"{P}rg-ub"            # org-A record groups of U: READER through GU / GUB


def _world() -> tuple[list[dict], list[dict]]:
    def unstamped(a: str) -> dict:
        return _node("App", a, with_org=False, name=a, type="ONEDRIVE", appGroup="OneDrive", scope="team", isActive=True, createdAtTimestamp=1)

    def link(o: str, a: str) -> dict:
        return {"type": "ORG_APP_RELATION", "from": o, "to": a, "props": {"createdAtTimestamp": 1}}

    n = [_node("Organization", o, with_org=False, name=o, accountType="enterprise", isActive=True) for o in (OA, OB)]
    n += [_node("User", UA, with_org=False, orgId=OA, userId=UA_M, email="ugu@example.com", fullName="Ugu", isActive=True),
          _node("Teams", TA, with_org=False, orgId=OA, name="ta"), unstamped(U), unstamped(UBL),
          _node("Group", GU, with_org=False, groupName="gu", externalGroupId="gu", connectorName="ONEDRIVE", connectorId=U),
          _node("Group", GUB, with_org=False, groupName="gub", externalGroupId="gub", connectorName="ONEDRIVE", connectorId=UBL),
          rec(R_U, "ru", connector_id=U, orgId=OA), rec(R_UB, "rub", connector_id=U, orgId=OA),
          rg(RG_U, RG_U, group_type="DRIVE", connector="ONEDRIVE", connectorId=U, orgId=OA),
          rg(RG_UB, RG_UB, group_type="DRIVE", connector="ONEDRIVE", connectorId=U, orgId=OA)]
    e = [link(OA, U), link(OB, UBL), perm(UA, TA), user_app(TA, U), perm(UA, GU, role="WRITER"), perm(UA, GUB, role="WRITER"),
         perm(GU, R_U, grant_type="GROUP", role="WRITER"), perm(GUB, R_UB, grant_type="GROUP", role="WRITER"),
         perm(TA, R_U, grant_type="TEAM", role="READER"), perm(TA, R_UB, grant_type="TEAM", role="READER"),
         perm(GU, RG_U, grant_type="GROUP", role="READER"), perm(GUB, RG_UB, grant_type="GROUP", role="READER")]
    return n, e


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    store.name = request.param
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _role(be, kind: str, node_id: str) -> list:
    if isinstance(be, _Neo4j):
        call = be.provider._get_permission_role_cypher(kind, "node", "u")
        label = {"record": "Record", "recordGroup": "RecordGroup"}[kind]
        rows = await be.provider.client.execute_query(
            f"MATCH (node:{label} {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": UA, "org_id": OA})
        return [r["permission_role"] for r in rows]
    coll = {"record": "records", "recordGroup": "recordGroups"}[kind]
    frag = be.provider._get_permission_role_aql(kind, "node", "u")
    rows = await be._aql(f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {frag} RETURN permission_role",
                         {"node": f"{coll}/{node_id}", "user": UA})
    return [r for row in rows for r in (row if isinstance(row, list) else [row])]


async def test_a_group_of_an_unstamped_connector_of_the_org_grants_its_record_role(be) -> None:
    assert await _role(be, "record", R_U) == ["WRITER"]


async def test_a_group_of_an_unstamped_connector_of_another_org_grants_nothing_on_a_record(be) -> None:
    assert await _role(be, "record", R_UB) == ["READER"]          # the team's READER only


async def test_a_group_of_an_unstamped_connector_of_the_org_grants_its_record_group_role(be) -> None:
    assert await _role(be, "recordGroup", RG_U) == ["READER"]


async def test_the_entity_access_context_holds_the_record_groups_of_such_a_group_and_not_of_another_orgs(be) -> None:
    ctx = await be.provider.get_entity_access_context(UA_M, OA)
    assert U in {a["id"] for a in ctx["apps"]}
    assert set(ctx["record_group_ids"]) == {RG_U}


async def test_the_v3_grantees_hold_the_group_of_an_unstamped_connector_of_the_org_and_not_of_another(be) -> None:
    if not isinstance(be, _Neo4j):
        return                                                           # ArangoDB reads these through get_knowledge_hub_access_v3
    grantees = await be.provider._kh_v3_connector_grantees(UA, U, None)
    assert GU in grantees and GUB not in grantees
