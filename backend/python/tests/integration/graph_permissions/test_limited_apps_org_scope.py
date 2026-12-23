"""A connector with an access limit is reached only inside the request's organisation, on Neo4j and ArangoDB.

The arms that read a limit (the connector gate, ``get_gated_apps`` and the entity access context) must also keep the rules
every other arm keeps: a user who is not of the request org reaches no App, and an
unstamped App is of an org only when that org is the one linked to it.

World: orgs A and B. Org A's limited apps LC (CREATOR, created by userId "c") and LO (ORG). An unstamped CREATOR app L1
linked by ORG_APP_RELATION to A only, and an unstamped CREATOR app L2 linked to both A and B. Every user holds a user-app link to each of them. Users, all with userId "c"
and a BELONGS_TO to org A: UA (of org A), UB (of org B, also a BELONGS_TO to B) and UN (no orgId)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import _node, app, bt, user_app
from .test_kh_root_one_row_per_app import _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration
P = "dup-lim-"
OA, OB = f"{P}oa", f"{P}ob"
UA, UB, UN = f"{P}ua", f"{P}ub", f"{P}un"
LC, LO, L1, L2 = f"{P}lc", f"{P}lo", f"{P}l1", f"{P}l2"
CREATOR = f"{P}c"
ORG_A_LIMITED = {LC, LO, L1}
ALL_LIMITED = ORG_A_LIMITED | {L2}


def _limited(node_id: str, limit: str, **props) -> dict:
    return app(node_id, node_id, connector="JIRA", app_group="Test", permissionModel="APP_LEVEL", accessLimit=limit,
               createdBy=CREATOR, with_org=False, **props)


def _world() -> tuple[list[dict], list[dict]]:
    nodes = [_node("Organization", o, with_org=False, name=o, accountType="enterprise", isActive=True) for o in (OA, OB)]
    nodes += [
        _node("User", UA, with_org=False, orgId=OA, userId=CREATOR, email="lim-a@example.com", fullName="A", isActive=True),
        _node("User", UB, with_org=False, orgId=OB, userId=CREATOR, email="lim-b@example.com", fullName="B", isActive=True),
        _node("User", UN, with_org=False, userId=CREATOR, email="lim-n@example.com", fullName="N", isActive=True),
        _limited(LC, "CREATOR", orgId=OA), _limited(LO, "ORG", orgId=OA), _limited(L1, "CREATOR"), _limited(L2, "CREATOR"),
    ]

    def link(org: str, app_id: str) -> dict:
        return {"type": "ORG_APP_RELATION", "from": org, "to": app_id, "props": {"createdAtTimestamp": 1}}

    edges = [link(OA, LC), link(OA, LO), link(OA, L1), link(OA, L2), link(OB, L2),
             bt(UA, OA, "ORGANIZATION"), bt(UB, OB, "ORGANIZATION"), bt(UB, OA, "ORGANIZATION"), bt(UN, OA, "ORGANIZATION"),
             *(user_app(u, a) for u in (UA, UB, UN) for a in (LC, LO, L1, L2))]
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


async def _gate(be, user: str, org) -> set:
    return set((await be.provider.get_knowledge_hub_access_context_v2(user, org)).get("gated_app_ids") or [])


async def _gated_apps(be, user: str, org) -> set:
    return {a.get("_key") or a.get("id") for a in await be.provider.get_gated_apps(user, org)}


async def _context_apps(be, org) -> set:
    ctx = await be.provider.get_entity_access_context(CREATOR, org)
    return {a["id"] for a in (ctx or {}).get("apps") or []}


async def test_a_member_reaches_the_limited_apps_of_their_org(be) -> None:
    assert await _gate(be, UA, OA) & ALL_LIMITED == ORG_A_LIMITED
    assert await _gated_apps(be, UA, OA) & ALL_LIMITED == ORG_A_LIMITED
    assert await _context_apps(be, OA) & ALL_LIMITED == ORG_A_LIMITED


@pytest.mark.parametrize(("user", "org"), [(UB, OA), (UN, OA), (UN, OB)],
                         ids=["org_b_user_in_org_a", "no_org_user_in_org_a", "no_org_user_in_org_b"])
async def test_a_user_not_of_the_org_reaches_no_limited_app(be, user, org) -> None:
    assert not await _gate(be, user, org) & ALL_LIMITED
    assert not await _gated_apps(be, user, org) & ALL_LIMITED


async def test_org_b_reaches_none_of_org_a_s_limited_apps(be) -> None:
    assert not await _gate(be, UB, OB) & ALL_LIMITED
    assert not await _gated_apps(be, UB, OB) & ALL_LIMITED
    assert not await _context_apps(be, OB) & ALL_LIMITED


@pytest.mark.parametrize("org", ["", None], ids=["empty_org", "no_org"])
async def test_no_org_reaches_no_limited_app(be, org) -> None:
    assert not await _context_apps(be, org) & ALL_LIMITED
    for user in (UA, UB, UN):
        assert not await _gate(be, user, org) & ALL_LIMITED
        assert not await _gated_apps(be, user, org) & ALL_LIMITED
