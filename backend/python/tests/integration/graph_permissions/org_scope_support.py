"""A shared world for the org-scope tests: an org-A user forged into principals of org B, on both graph engines.

The user ``UA`` of org A really sits in two org-A teams (``TA``, ``TA2``) and is forged into a team of org B (``TB``), teams with a
null, a missing and an empty ``orgId``, and a group and a role of org B. Those hold grants on org-A collections, connectors,
records and record groups, and ``TB`` also holds org B's own connector and collection. Every call that decides what a user reaches
through a team, group or role must count only a principal of the content's own organization, so each test asserts that what the
same-org path gives is kept and what only a principal of another org gives is not. Used by ``test_*_org_scope.py``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import (
    KB,
    ORG,
    _node,
    app,
    authenticated_as,
    bt,
    perm,
    rec,
    rg,
    user_app,
)
from .test_kh_root_one_row_per_app import PREFIX, _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable

P = f"{PREFIX}os-"
ORG_B = "org-2"
UA, UA_M = f"{P}ua", f"{P}ua-m"              # the org-A user (graph key, userId)
TA, TA2, TB = f"{P}ta", f"{P}ta2", f"{P}tb"  # org-A teams the user is in, and an org-B team the user is forged into
TNULL, TMISS, TEMPTY = f"{P}tnull", f"{P}tmiss", f"{P}tempty"
GB, RB = f"{P}gb", f"{P}rb"                  # a group and a role of org B holding grants on org-A content

A_FORGED = f"{P}a-forged"      # org-A connector that only TB relates to
A_OK = f"{P}a-ok"              # org-A connector TA and TB relate to
A_NULL, A_MISS, A_EMPTY = f"{P}a-null", f"{P}a-miss", f"{P}a-empty"
KB_FORGED = f"{P}kb-forged"    # org-A collection shared to TB only (WRITER)
KB_MIX = f"{P}kb-mix"          # org-A collection: TA READER, TB WRITER
KB_MIX2 = f"{P}kb-mix2"        # org-A collection: the user directly READER, TB OWNER
KB_OWN = f"{P}kb-own"          # org-A collection the user holds directly as WRITER (the control for write access)
KB_NULL = f"{P}kb-null"        # org-A collection shared by TNULL
KB_W = f"{P}kb-w"              # org-A collection nobody holds yet (the target of the grant writer)
B_APP, B_KB = f"{P}b-app", f"{P}b-kb"        # org B's own connector and collection, held by TB
REC_MIX, RG_MIX = f"{P}rec-mix", f"{P}rg-mix"            # content: TA READER, TB WRITER
REC_GRP, REC_ROLE = f"{P}rec-grp", f"{P}rec-role"        # record: TA READER, org-B group / role WRITER
RG_GRP, RG_ROLE = f"{P}rg-grp", f"{P}rg-role"            # record group: the same
RG_FORGED = f"{P}rg-forged"                              # record group only TB holds
RG_GB = f"{P}rg-gb"                                      # record group only the org-B group holds
REC_B = f"{P}rec-b"                                      # a record of org B's collection
REC_KF, REC_KM, REC_OWN = f"{P}rec-kf", f"{P}rec-km", f"{P}rec-own"  # records of KB_FORGED, KB_MIX, KB_OWN
GN, GF, RN = f"{P}gn", f"{P}gf", f"{P}rn"          # a group and a role with NO orgId: GN, RN of a connector of org A; GF of one of org B
REC_GN, REC_GF, REC_RN = f"{P}rec-gn", f"{P}rec-gf", f"{P}rec-rn"   # records: TA READER, and that unstamped group / role WRITER
REC_CF, REC_CG, REC_CK = f"{P}rec-cf", f"{P}rec-cg", f"{P}rec-ck"   # indexed records of connector A_OK held by TB, by GB, and (control) by TA
A_G1, A_G2 = f"{P}a-g1", f"{P}a-g2"                    # org-A connectors held by the unstamped group GN (of an org-A connector) and GF (of an org-B one)
A_X, A_Y = f"{P}a-x", f"{P}a-y"                          # connectors whose only records are held by principals of org B (A_X) / of org A (A_Y)
REC_X, REC_X2, REC_Y = f"{P}rec-x", f"{P}rec-x2", f"{P}rec-y"
SRC = f"{P}src"                                          # the source account UA authenticated A_OK as, itself in TB
FOREIGN_OR_UNOWNED_APPS = {A_FORGED, A_NULL, A_MISS, A_EMPTY, KB_FORGED, KB_NULL, B_APP, B_KB}


def world() -> tuple[list[dict], list[dict]]:
    n = [_node("User", UA, userId=UA_M, email="os@example.com", fullName="Os", isActive=True)]
    n += [_node("Teams", TA, name="ta"), _node("Teams", TA2, name="ta2"), _node("Teams", TB, orgId=ORG_B, name="tb"),
          _node("Teams", TNULL, orgId=None, name="tnull"), _node("Teams", TMISS, with_org=False, name="tmiss"),
          _node("Teams", TEMPTY, orgId="", name="tempty")]
    n += [_node("Group", GB, orgId=ORG_B, groupName="gb", externalGroupId="gb", connectorName="ONEDRIVE"),
          _node("Role", RB, orgId=ORG_B, name="rb", externalRoleId="rb", connectorName="ONEDRIVE", connectorId=A_OK,
                createdAtTimestamp=1)]
    for a in (A_FORGED, A_OK, A_NULL, A_MISS, A_EMPTY):
        n.append(app(a, a, connector="ONEDRIVE", app_group="OneDrive", scope="team"))
    for k in (KB_FORGED, KB_MIX, KB_MIX2, KB_OWN, KB_NULL, KB_W):
        n.append(app(k, k, connector=KB, app_group="Local Storage", scope="personal"))
    n += [app(B_APP, "b app", connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=ORG_B),
          app(B_KB, "b kb", connector=KB, app_group="Local Storage", scope="personal", orgId=ORG_B)]
    n += [_node("Group", GN, with_org=False, groupName="gn", externalGroupId="gn", connectorName="ONEDRIVE", connectorId=A_OK),
          _node("Group", GF, with_org=False, groupName="gf", externalGroupId="gf", connectorName="ONEDRIVE", connectorId=B_APP),
          _node("Role", RN, with_org=False, name="rn", externalRoleId="rn", connectorName="ONEDRIVE", connectorId=A_OK, createdAtTimestamp=1),
          app(A_G1, A_G1, connector="ONEDRIVE", app_group="OneDrive", scope="team"),
          app(A_G2, A_G2, connector="ONEDRIVE", app_group="OneDrive", scope="team"),
          app(A_X, A_X, connector="ONEDRIVE", app_group="OneDrive", scope="team"), app(A_Y, A_Y, connector="ONEDRIVE", app_group="OneDrive", scope="team"),
          _node("User", SRC, userId=f"{SRC}-m", email="src@example.com", fullName="Src", isActive=True)]
    n += [rec(r, r, connector_id=A_OK) for r in (REC_MIX, REC_GRP, REC_ROLE, REC_GN, REC_GF, REC_RN)]
    n += [rec(r, r, connector_id=c, virtualRecordId=f"{r}-v", indexingStatus="COMPLETED")
          for r, c in ((REC_CF, A_OK), (REC_CG, A_OK), (REC_CK, A_OK), (REC_X, A_X), (REC_X2, A_X), (REC_Y, A_Y))]
    n += [rg(g, g, group_type="DRIVE", connector="ONEDRIVE", connectorId=A_OK)
          for g in (RG_MIX, RG_GRP, RG_ROLE, RG_FORGED, RG_GB)]
    n += [rec(REC_B, "rec b", connector_id=B_KB, origin="UPLOAD", orgId=ORG_B, virtualRecordId=f"{REC_B}-v", indexingStatus="COMPLETED"),
          rec(REC_KF, "rec kf", connector_id=KB_FORGED, origin="UPLOAD", virtualRecordId=f"{REC_KF}-v", indexingStatus="COMPLETED"),
          rec(REC_KM, "rec km", connector_id=KB_MIX, origin="UPLOAD", virtualRecordId=f"{REC_KM}-v", indexingStatus="COMPLETED"),
          rec(REC_OWN, "rec own", connector_id=KB_OWN, origin="UPLOAD", virtualRecordId=f"{REC_OWN}-v", indexingStatus="COMPLETED")]
    # memberships: the user really in TA, TA2, forged into TB, the org-less teams, and the org-B group and role (as WRITER, so the
    # edge's own role never hides what the group's grant gives)
    e = [perm(UA, TA, role="READER"), perm(UA, TA2, role="READER"), perm(UA, TB, role="OWNER"), perm(UA, TNULL), perm(UA, TMISS),
         perm(UA, TEMPTY), perm(UA, GB, role="WRITER"), perm(UA, RB, role="WRITER")]
    e += [user_app(TB, A_FORGED), user_app(TA, A_OK), user_app(TB, A_OK), user_app(TNULL, A_NULL), user_app(TMISS, A_MISS),
          user_app(TEMPTY, A_EMPTY), user_app(TB, B_APP)]
    e += [perm(TB, KB_FORGED, grant_type="TEAM", role="WRITER"),
          perm(TA, KB_MIX, grant_type="TEAM", role="READER"), perm(TB, KB_MIX, grant_type="TEAM", role="WRITER"),
          perm(UA, KB_MIX2, role="READER"), perm(TB, KB_MIX2, grant_type="TEAM", role="OWNER"),
          perm(UA, KB_OWN, role="WRITER"),
          perm(TNULL, KB_NULL, grant_type="TEAM", role="WRITER"),
          perm(TB, B_KB, grant_type="TEAM", role="WRITER")]
    e += [perm(TA, REC_MIX, grant_type="TEAM", role="READER"), perm(TB, REC_MIX, grant_type="TEAM", role="WRITER"),
          perm(TA, RG_MIX, grant_type="TEAM", role="READER"), perm(TB, RG_MIX, grant_type="TEAM", role="WRITER"),
          perm(TA, REC_GRP, grant_type="TEAM", role="READER"), perm(GB, REC_GRP, grant_type="GROUP", role="WRITER"),
          perm(TA, REC_ROLE, grant_type="TEAM", role="READER"), perm(RB, REC_ROLE, grant_type="ROLE", role="WRITER"),
          perm(TA, RG_GRP, grant_type="TEAM", role="READER"), perm(GB, RG_GRP, grant_type="GROUP", role="WRITER"),
          perm(TA, RG_ROLE, grant_type="TEAM", role="READER"), perm(RB, RG_ROLE, grant_type="ROLE", role="WRITER"),
          perm(TB, RG_FORGED, grant_type="TEAM", role="WRITER"), perm(GB, RG_GB, grant_type="GROUP", role="WRITER")]
    e += [perm(UA, GN, role="WRITER"), perm(UA, GF, role="WRITER"), perm(UA, RN, role="WRITER"),
          perm(TA, REC_GN, grant_type="TEAM", role="READER"), perm(GN, REC_GN, grant_type="GROUP", role="WRITER"),
          perm(TA, REC_GF, grant_type="TEAM", role="READER"), perm(GF, REC_GF, grant_type="GROUP", role="WRITER"),
          perm(TA, REC_RN, grant_type="TEAM", role="READER"), perm(RN, REC_RN, grant_type="ROLE", role="WRITER")]
    e += [perm(TB, REC_CF, grant_type="TEAM", role="WRITER"), perm(GB, REC_CG, grant_type="GROUP", role="WRITER"),
          perm(TA, REC_CK, grant_type="TEAM", role="READER"),
          perm(TB, REC_X, grant_type="TEAM", role="WRITER"), perm(GB, REC_X2, grant_type="GROUP", role="WRITER"),
          perm(TA, REC_Y, grant_type="TEAM", role="READER")]
    e += [perm(GN, A_G1, grant_type="GROUP", role="READER"), perm(GF, A_G2, grant_type="GROUP", role="READER")]
    e += [authenticated_as(UA, SRC, A_OK), perm(SRC, TB, role="WRITER")]       # the source account sits in a team of org B
    e += [perm(UA, B_KB, role="WRITER")]                                      # a forged direct edge to org B's collection
    e += [bt(REC_B, B_KB), bt(REC_KF, KB_FORGED), bt(REC_KM, KB_MIX), bt(REC_OWN, KB_OWN)]
    return n, e


def store_fixture() -> Callable[..., AsyncIterator]:
    """A fixture of the world loaded into each engine in turn. A test file binds it to ``be`` (a name this module does not export, so
    a test parameter of that name shadows no import)."""

    @pytest.fixture(params=["neo4j", "arango"])
    async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
        store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
        store.name = request.param
        await store.drop()
        await store.load(*world())
        yield store
        await store.drop()

    return be


async def role_walk(be, kind: str, node_id: str, user: str = UA) -> list:
    """The raw role subquery for the user on one node (app, kb, record, recordGroup), as the listing computes it."""
    if isinstance(be, _Neo4j):
        call = be.provider._get_permission_role_cypher(kind, "node", "u")
        label = {"app": "App", "kb": "App", "record": "Record", "recordGroup": "RecordGroup"}[kind]
        rows = await be.provider.client.execute_query(
            f"MATCH (node:{label} {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": user, "org_id": ORG})
        return [r["permission_role"] for r in rows]
    coll = {"app": "apps", "kb": "apps", "record": "records", "recordGroup": "recordGroups"}[kind]
    frag = be.provider._get_permission_role_aql(kind, "node", "u")
    rows = await be._aql(f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {frag} RETURN permission_role",
                         {"node": f"{coll}/{node_id}", "user": user})
    return [r for row in rows for r in row]


async def team_edges_to(be, kb_id: str) -> list[str]:
    """The ids of the teams holding a PERMISSION edge to the collection (what the grant writer must not add for another org)."""
    if isinstance(be, _Neo4j):
        rows = await be.provider.client.execute_query(
            "MATCH (t:Teams)-[e:PERMISSION]->(k:App {id: $kb}) RETURN t.id AS id", parameters={"kb": kb_id})
        return sorted(r["id"] for r in rows)
    rows = await be._aql("FOR e IN permission FILTER e._to == @to AND STARTS_WITH(e._from, 'teams/') RETURN SPLIT(e._from, '/')[1]",
                         {"to": f"apps/{kb_id}"})
    return sorted(rows)
