"""A node's role counts only grants of its own organisation, on Neo4j and ArangoDB.

The role walk reads grants on the node and on what it inherits from. An ancestor of another organisation (a stale inheritance edge) is
no permission target, and an ORG grant counts only when the node's organisation holds it, not another organisation the user still
has a membership edge to. So neither can raise a role the user's own grants give.

World: orgs A and B. User U of org A, a member of team T_A of org A and (stale) of team T_B of org B, with membership edges to A and
(stale) B. Records of org A, each read by U directly as READER:
- R_FOREIGN inherits from group G_B of org B, on which T_B holds WRITER;
- R_ORG_B is granted WRITER by org B;
- R_OWN inherits from group G_A of org A, on which T_A holds WRITER (still WRITER);
- R_ORG_A is granted WRITER by org A (still WRITER).
Group G_A2 of org A, read by U directly as READER, inherits from G_B."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import CONFLUENCE, _node, app, bt, ip, perm, rec, rg
from .loaders import NODE_TARGETS
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration
P = "dup-ir-"
OA, OB = f"{P}oa", f"{P}ob"
U, C = f"{P}u", f"{P}c"
T_A, T_B, G_A, G_B, G_A2 = f"{P}t-a", f"{P}t-b", f"{P}g-a", f"{P}g-b", f"{P}g-a2"
R_FOREIGN, R_ORG_B, R_OWN, R_ORG_A = f"{P}r-foreign", f"{P}r-org-b", f"{P}r-own", f"{P}r-org-a"


def _of(org: str, node: dict) -> dict:
    node["props"]["orgId"] = org
    return node


def _group(node_id: str, org: str) -> dict:
    return _of(org, rg(node_id, node_id, group_type="CONFLUENCE_SPACES", connector=CONFLUENCE, connectorId=C,
                       externalGroupId=node_id))


def _world() -> tuple[list[dict], list[dict]]:
    nodes = [_node("Organization", o, with_org=False, name=o, accountType="enterprise", isActive=True) for o in (OA, OB)]
    nodes += [
        _of(OA, _node("User", U, userId=f"{P}um", email="ir-u@example.com", fullName="U", isActive=True)),
        _of(OA, app(C, "C", connector=CONFLUENCE, app_group="Atlassian")),
        _of(OA, _node("Teams", T_A, name=T_A)), _of(OB, _node("Teams", T_B, name=T_B)),
        _group(G_A, OA), _group(G_B, OB), _group(G_A2, OA),
    ]
    nodes += [_of(OA, rec(r, r, record_type="CONFLUENCE_PAGE", connector_id=C)) for r in (R_FOREIGN, R_ORG_B, R_OWN, R_ORG_A)]
    edges = [
        bt(U, OA, "ORGANIZATION"), bt(U, OB, "ORGANIZATION"), perm(U, T_A), perm(U, T_B),
        perm(T_B, G_B, grant_type="TEAM", role="WRITER"), perm(T_A, G_A, grant_type="TEAM", role="WRITER"),
        ip(R_FOREIGN, G_B), ip(R_OWN, G_A), ip(G_A2, G_B),
        perm(OB, R_ORG_B, grant_type="ORG", role="WRITER"), perm(OA, R_ORG_A, grant_type="ORG", role="WRITER"),
    ]
    edges += [perm(U, n, role="READER") for n in (R_FOREIGN, R_ORG_B, R_OWN, R_ORG_A, G_A2)]
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _role(be, node_type: str, kind: str, node_id: str) -> str | None:
    if isinstance(be, _Neo4j):
        call = be.provider._get_permission_role_cypher(node_type, "node", "u")
        rows = await be.provider.client.execute_query(
            f"MATCH (node:{kind} {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": U, "org_id": OA},
        )
        return rows[0]["permission_role"] if rows else None
    fragment = be.provider._get_permission_role_aql(node_type, "node", "u")
    rows = await be._aql(
        f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {fragment} "
        "RETURN IS_ARRAY(permission_role) ? FIRST(permission_role) : permission_role",
        {"node": f"{NODE_TARGETS[kind]}/{node_id}", "user": U},
    )
    return rows[0] if rows else None


@pytest.mark.parametrize(("node_type", "kind", "node_id", "expected"), [
    ("record", "Record", R_FOREIGN, "READER"),
    ("record", "Record", R_ORG_B, "READER"),
    ("recordGroup", "RecordGroup", G_A2, "READER"),
    ("record", "Record", R_OWN, "WRITER"),
    ("record", "Record", R_ORG_A, "WRITER"),
], ids=["inherits_from_another_org", "org_grant_of_another_org", "group_inherits_from_another_org",
        "inherits_in_own_org", "org_grant_of_own_org"])
async def test_a_role_counts_only_grants_of_the_node_s_org(be, node_type, kind, node_id, expected) -> None:
    assert await _role(be, node_type, kind, node_id) == expected
