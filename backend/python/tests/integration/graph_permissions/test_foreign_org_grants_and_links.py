"""Grants and links that name another organisation count for nothing, and an unstamped connector of the request's organisation
counts like a stamped one (Neo4j and ArangoDB).

- The entity access context counts an ORG grant on a record group only when the request's organisation holds it, not another
  organisation the user still has a membership edge to.
- A record's details name a collection of the request's organisation only: a team grant on a collection of another organisation,
  which the record is linked to, names nothing.
- The connector gate admits a connector with no orgId when the request's organisation is the one organisation linked to it, through a
  user-app edge and through an authenticated source account, and never one linked to two organisations.

World: orgs A and B. User U of org A, with a membership edge to A and a stale one to B, reaches the record-level connector C.
Record groups G_A (an ORG grant held by org A) and G_B (an ORG grant held by org B only), both of org A and of C. Records R_B
(of org A's collection K_A, with a stale link only to collection K_B of org B) and R_A (linked to collection K_A of org A); U reads both directly and is a member of
team T of org A, which holds a grant on K_A and K_B. Unstamped connectors U1 (linked to A) and U2 (linked to A and B), each with a
user-app edge from U, and U3 (linked to A), reached through an authenticated source account."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import (
    CONFLUENCE,
    _node,
    app,
    authenticated_as,
    bt,
    perm,
    rec,
    rg,
    user_app,
)
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration
P = "dup-fg-"
OA, OB = f"{P}oa", f"{P}ob"
U, SRC, USER_ID = f"{P}u", f"{P}src", f"{P}um"
C, G_A, G_B = f"{P}c", f"{P}g-a", f"{P}g-b"
K_A, K_B, R_A, R_B, T = f"{P}k-a", f"{P}k-b", f"{P}r-a", f"{P}r-b", f"{P}t"
U1, U2, U3 = f"{P}u1", f"{P}u2", f"{P}u3"


def _a(node: dict) -> dict:
    node["props"]["orgId"] = OA
    return node


def _world() -> tuple[list[dict], list[dict]]:
    nodes = [_node("Organization", o, with_org=False, name=o, accountType="enterprise", isActive=True) for o in (OA, OB)]
    nodes += [
        _a(_node("User", U, userId=USER_ID, email="fg-u@example.com", fullName="U", isActive=True)),
        _a(_node("User", SRC, userId=f"{P}srcm", email="fg-src@example.com", fullName="Src", isActive=True)),
        _a(app(C, "C", connector=CONFLUENCE, app_group="Atlassian")),
        _a(rg(G_A, "G_A", group_type="CONFLUENCE_SPACES", connector=CONFLUENCE, connectorId=C, externalGroupId=G_A)),
        _a(rg(G_B, "G_B", group_type="CONFLUENCE_SPACES", connector=CONFLUENCE, connectorId=C, externalGroupId=G_B)),
        _a(app(K_A, "K_A", connector="KB", app_group="Local Storage", scope="personal")),
        app(K_B, "K_B", connector="KB", app_group="Local Storage", scope="personal", orgId=OB),
        _a(rec(R_A, "R_A", origin="UPLOAD", connector_id=K_A, connectorName="KB", virtualRecordId=f"{R_A}-v",
               indexingStatus="COMPLETED")),
        _a(rec(R_B, "R_B", origin="UPLOAD", connector_id=K_A, connectorName="KB", virtualRecordId=f"{R_B}-v",
               indexingStatus="COMPLETED")),
        _a(_node("Teams", T, name=T)),
    ]
    nodes += [app(x, x, connector="JIRA", app_group="Atlassian", with_org=False) for x in (U1, U2, U3)]

    def link(org: str, app_id: str) -> dict:
        return {"type": "ORG_APP_RELATION", "from": org, "to": app_id, "props": {"createdAtTimestamp": 1}}

    edges = [
        bt(U, OA, "ORGANIZATION"), bt(U, OB, "ORGANIZATION"), user_app(U, C),
        perm(OA, G_A, grant_type="ORG"), perm(OB, G_B, grant_type="ORG"),
        bt(R_A, K_A), bt(R_B, K_B), perm(U, R_A), perm(U, R_B), perm(U, T),
        perm(T, K_A, grant_type="TEAM", role="WRITER"), perm(T, K_B, grant_type="TEAM", role="WRITER"),
        link(OA, U1), link(OA, U2), link(OB, U2), link(OA, U3),
        user_app(U, U1), user_app(U, U2), authenticated_as(U, SRC, U3),
    ]
    for e in edges:
        if e["type"] == "AUTHENTICATED_AS":
            e["props"]["orgId"] = OA
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def test_an_org_grant_counts_only_when_the_request_org_holds_it(be) -> None:
    ctx = await be.provider.get_entity_access_context(USER_ID, OA)
    groups = set(ctx["record_group_ids"])
    assert G_A in groups          # the request org's own ORG grant
    assert G_B not in groups      # held by org B, reached only through a stale membership edge


async def test_a_record_s_details_name_no_collection_of_another_org(be) -> None:
    own = await be.provider.check_record_access_with_details(USER_ID, OA, R_A)
    assert (own["knowledgeBase"] or {}).get("id") == K_A
    foreign = await be.provider.check_record_access_with_details(USER_ID, OA, R_B)
    assert (foreign["knowledgeBase"] or {}).get("id") != K_B           # no other org's collection is named
    assert foreign["permissions"][0]["relationship"] == "READER"       # and its team grant lends no role


async def test_the_gate_admits_an_unstamped_connector_of_the_org_alone(be) -> None:
    gated = {a.get("_key") or a.get("id") for a in await be.provider.get_gated_apps(U, OA)}
    assert {U1, U3} <= gated      # linked to org A alone: a user-app edge, an authenticated source account
    assert U2 not in gated        # linked to two orgs: no org's
    assert not {a.get("_key") or a.get("id") for a in await be.provider.get_gated_apps(U, OB)} & {U1, U2, U3}
