"""Every principal of the record role walk still grants, or still denies, on Neo4j and ArangoDB.

The role of a user on a record comes from five kinds of grant: the user's own, a group's or a role's the user holds, a team's, and the
organisation's; the user's linked source account (AUTHENTICATED_AS, per connector) holds grants of its own and joins its groups and
roles. A group's or role's role is the lesser of the user's membership role and the grant's (members here are WRITERs). One read per case, each
on a record of its own, in one connector:

- user: the user's direct grant
- linked: a direct grant of the linked account (a user who is not linked does not get it)
- group: the user is in a group, the group grants the record (a GROUP grant)
- linked group: the linked account is in the group
- role: the user holds a role, the role grants the record with a ROLE grant
- linked role: the linked account holds the role
- role by a GROUP grant: the role's grant of type GROUP is no grant (Neo4j reads any grant type of a role, and answers WRITER)
- team, organisation
- no grant: nothing
- a stranger (a user without the link, group, role, team or organisation) reads nothing of these
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import CONFLUENCE, _node, app, authenticated_as, bt, perm, rec
from .loaders import NODE_TARGETS
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration
P = "dup-rp-"
ORG = f"{P}org"
U, S, STRANGER = f"{P}u", f"{P}s", f"{P}x"
C = f"{P}c"
G, G_LINKED, RL, RL_LINKED, RL_BAD, T = (f"{P}g", f"{P}g-linked", f"{P}rl", f"{P}rl-linked", f"{P}rl-bad", f"{P}t")
CASES = {  # record -> the role U reads on it
    "r-user": "READER", "r-linked": "WRITER", "r-group": "WRITER", "r-linked-group": "WRITER",
    "r-role": "WRITER", "r-linked-role": "READER", "r-role-group-typed": None, "r-team": "WRITER", "r-org": "READER", "r-none": None,
}


def _rid(name: str) -> str:
    return f"{P}{name}"


def _world() -> tuple[list[dict], list[dict]]:
    nodes = [_node("Organization", ORG, with_org=False, name=ORG, accountType="enterprise", isActive=True)]
    nodes += [_node("User", u, userId=f"{u}-m", email=f"{u}@example.com", fullName=u, isActive=True) for u in (U, S, STRANGER)]
    nodes += [app(C, "C", connector=CONFLUENCE, app_group="Atlassian"), _node("Teams", T, name=T)]
    nodes += [_node("Group", g, groupName=g, externalGroupId=g, connectorName="CONFLUENCE", connectorId=C) for g in (G, G_LINKED)]
    nodes += [_node("Role", r, name=r, externalRoleId=r, connectorName="CONFLUENCE", connectorId=C, createdAtTimestamp=1)
              for r in (RL, RL_LINKED, RL_BAD)]
    nodes += [rec(_rid(n), n, record_type="CONFLUENCE_PAGE", connector_id=C) for n in CASES]
    for n in nodes:
        if n["kind"] != "Organization":
            n["props"]["orgId"] = ORG
    edges = [bt(u, ORG, "ORGANIZATION") for u in (U, S, STRANGER)] + [authenticated_as(U, S, C)]
    edges += [
        perm(U, _rid("r-user")),
        perm(S, _rid("r-linked"), role="WRITER"),
        perm(U, G, role="WRITER"), perm(G, _rid("r-group"), grant_type="GROUP", role="WRITER"),
        perm(S, G_LINKED, role="WRITER"), perm(G_LINKED, _rid("r-linked-group"), grant_type="GROUP", role="WRITER"),
        perm(U, RL, role="WRITER"), perm(RL, _rid("r-role"), grant_type="ROLE", role="WRITER"),
        perm(S, RL_LINKED, role="WRITER"), perm(RL_LINKED, _rid("r-linked-role"), grant_type="ROLE", role="READER"),
        perm(U, RL_BAD), perm(RL_BAD, _rid("r-role-group-typed"), grant_type="GROUP", role="WRITER"),
        perm(U, T), perm(T, _rid("r-team"), grant_type="TEAM", role="WRITER"),
        perm(ORG, _rid("r-org"), grant_type="ORG", role="READER"),
    ]
    # The stranger holds a grant to nothing here, but is a member of the organisation that grants r-org; and is the only one that has no
    # link: the linked account's grants never reach them.
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _role(be, user: str, name: str) -> str | None:
    node_id = _rid(name)
    if isinstance(be, _Neo4j):
        call = be.provider._get_permission_role_cypher("record", "node", "u")
        rows = await be.provider.client.execute_query(
            f"MATCH (node:Record {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": user, "org_id": ORG},
        )
        return rows[0]["permission_role"] if rows else None
    fragment = be.provider._get_permission_role_aql("record", "node", "u")
    rows = await be._aql(
        f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {fragment} "
        "RETURN IS_ARRAY(permission_role) ? FIRST(permission_role) : permission_role",
        {"node": f"{NODE_TARGETS['Record']}/{node_id}", "user": user},
    )
    return rows[0] if rows else None


@pytest.mark.parametrize("name", list(CASES))
async def test_each_principal_grants_what_it_holds(be, name: str) -> None:
    # Neo4j reads a role's grant of any type (path 5 has no type filter), ArangoDB only a ROLE grant: both answers are pinned.
    expected = "WRITER" if name == "r-role-group-typed" and isinstance(be, _Neo4j) else CASES[name]
    assert await _role(be, U, name) == expected, name


@pytest.mark.parametrize("name", list(CASES))
async def test_a_user_without_the_link_and_the_memberships_reads_only_the_organisation_grant(be, name: str) -> None:
    assert await _role(be, STRANGER, name) == ("READER" if name == "r-org" else None), name
