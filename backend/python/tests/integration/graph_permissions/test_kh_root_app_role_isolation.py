"""A team of another org gives a user nothing on an app, on both graph engines.

What a user reaches through a team is scoped to the request's organisation: the role walk of an app follows user -> team -> app only
through a team of the app's own organisation, and the connector gate only through principals of the request's. These cases write the
edges that would cross organisations: a team of org B holds a relation or a grant to an app of org A, and a user of org A sits in that
team. Each is asserted at the three places it would show: the connector gate, the role subquery and the root listing the gate feeds.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import KB, ORG, _node, app, perm, rec, rg, user_app
from .test_kh_root_one_row_per_app import PREFIX, _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

ORG_B = "org-2"
USER = f"{PREFIX}iso-u"
OTHER_ORG_USER = f"{PREFIX}iso-ub"


def _users() -> list[dict]:
    return [_node("User", USER, userId=f"{PREFIX}iso-m", email="iso@example.com", fullName="Iso", isActive=True),
            _node("User", OTHER_ORG_USER, orgId=ORG_B, userId=f"{PREFIX}iso-mb", email="isob@example.com", fullName="Iso B", isActive=True)]


def _world(kb: bool) -> tuple[list[dict], list[dict], dict[str, str]]:
    """Apps of org A reached only by teams of org B (``-forged``), by a same-org team and a team of org B (``-mixed``),
    and by a team of org A that the user is not in (``-stranger``)."""
    ids = {name: f"{PREFIX}iso-{'kb' if kb else 'conn'}-{name}" for name in ("forged", "mixed", "stranger")}
    nodes: list[dict] = []
    edges: list[dict] = []
    for name, app_id in ids.items():
        nodes.append(app(app_id, name, connector=KB, app_group="Local Storage", scope="personal") if kb
                     else app(app_id, name, connector="ONEDRIVE", app_group="OneDrive", scope="team"))
        team_b = f"{app_id}-tb"
        nodes.append(_node("Teams", team_b, orgId=ORG_B, name=team_b))
        edges.append(perm(OTHER_ORG_USER, team_b, role="READER"))
        if name != "stranger":
            edges.append(perm(USER, team_b, role="WRITER"))              # the org-A user is forged into the org-B team
        # the org-B team's grant to the org-A app: WRITER on a collection, a relation on a connector
        edges.append(perm(team_b, app_id, grant_type="TEAM", role="WRITER") if kb else user_app(team_b, app_id))
        if name != "forged":
            team_a = f"{app_id}-ta"
            nodes.append(_node("Teams", team_a, name=team_a))
            if name == "mixed":
                edges.append(perm(USER, team_a, role="READER"))
            edges.append(perm(team_a, app_id, grant_type="TEAM", role="READER") if kb else user_app(team_a, app_id))
    return nodes, edges, ids


MULTI_APP = f"{PREFIX}iso-multi-app-b"
MULTI_TEAM = f"{PREFIX}iso-multi-team-b"


def _multi_org() -> tuple[list[dict], list[dict]]:
    """The user also sits in a team of org B that holds an app of org B only: a person who belongs to two orgs."""
    return ([app(MULTI_APP, "multi", connector="ONEDRIVE", app_group="OneDrive", scope="team", orgId=ORG_B),
             _node("Teams", MULTI_TEAM, orgId=ORG_B, name=MULTI_TEAM)],
            [perm(USER, MULTI_TEAM, role="READER"), user_app(MULTI_TEAM, MULTI_APP)])


REC = f"{PREFIX}iso-rec"
REC_OK = f"{PREFIX}iso-rec-ok"
RG = f"{PREFIX}iso-rg"
RG_OK = f"{PREFIX}iso-rg-ok"
REC_APP = f"{PREFIX}iso-rec-app"


def _content() -> tuple[list[dict], list[dict]]:
    """A record and a record group each held by a team of org B that the org A user was forged into (``REC``, ``RG``), and by a
    team of org A the user is really in (``*_OK``)."""
    nodes = [app(REC_APP, "rec app", connector="ONEDRIVE", app_group="OneDrive", scope="team"),
             rec(REC, "r", connector_id=REC_APP), rec(REC_OK, "r ok", connector_id=REC_APP),
             rg(RG, "g", group_type="DRIVE", connector="ONEDRIVE", connectorId=REC_APP),
             rg(RG_OK, "g ok", group_type="DRIVE", connector="ONEDRIVE", connectorId=REC_APP),
             _node("Teams", f"{PREFIX}iso-c-tb", orgId=ORG_B, name="tb"), _node("Teams", f"{PREFIX}iso-c-ta", name="ta")]
    edges = [perm(USER, f"{PREFIX}iso-c-tb", role="WRITER"), perm(USER, f"{PREFIX}iso-c-ta", role="READER")]
    edges += [perm(f"{PREFIX}iso-c-tb", target, grant_type="TEAM", role="WRITER") for target in (REC, RG)]
    edges += [perm(f"{PREFIX}iso-c-ta", target, grant_type="TEAM", role="READER") for target in (REC_OK, RG_OK)]
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def backend(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = (_Arango(arango_provider, arango_settings) if request.param == "arango"
             else _Neo4j(neo4j_provider, neo4j_settings))
    await store.drop()
    (conn_nodes, conn_edges, _), (kb_nodes, kb_edges, _) = _world(False), _world(True)
    multi_nodes, multi_edges = _multi_org()
    content_nodes, content_edges = _content()
    await store.load([*_users(), *conn_nodes, *kb_nodes, *multi_nodes, *content_nodes],
                     [*conn_edges, *kb_edges, *multi_edges, *content_edges])
    yield store
    await store.drop()


async def _listed(store, user: str, org: str) -> list[dict]:
    gate = await store.provider.get_knowledge_hub_access_context_v2(user, org)
    result = await store.provider.get_knowledge_hub_root_nodes_v2(
        user_key=user, org_id=org, user_app_ids=list(gate["gated_app_ids"]), limit=50)
    return result["partitions"][0]["rows"]


@pytest.mark.parametrize("kb", [False, True], ids=["connector", "collection"])
async def test_a_team_of_another_org_does_not_admit_the_app(backend, kb: bool) -> None:
    """Gate and listing: neither the forged app nor an app only a stranger's team holds is reachable."""
    _, _, ids = _world(kb)
    gate = await backend.provider.get_knowledge_hub_access_context_v2(USER, ORG)
    assert ids["forged"] not in gate["gated_app_ids"]
    assert ids["stranger"] not in gate["gated_app_ids"]
    listed = {r["id"] for r in await _listed(backend, USER, ORG)}
    assert ids["forged"] not in listed and ids["stranger"] not in listed


@pytest.mark.parametrize("kb", [False, True], ids=["connector", "collection"])
async def test_a_team_of_another_org_gives_no_role(backend, kb: bool) -> None:
    _, _, ids = _world(kb)
    for name in ("forged", "stranger"):
        rows = await _role_rows(backend, ids[name], kb)
        assert rows == [None], (name, rows)


async def _role_rows(backend, app_id: str, kb: bool) -> list:
    """The raw role subquery for the user on the app, as the listing and the context read compute it."""
    if isinstance(backend, _Neo4j):
        call = backend.provider._get_permission_role_cypher("kb" if kb else "app", "node", "u")
        rows = await backend.provider.client.execute_query(
            f"MATCH (node:App {{id: $app}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"app": app_id, "user": USER, "org_id": ORG})
        return [r["permission_role"] for r in rows]
    fragment = backend.provider._get_permission_role_aql("kb" if kb else "app", "node", "u")
    rows = await backend._aql(
        f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {fragment} RETURN permission_role",
        {"node": f"apps/{app_id}", "user": USER})
    return [role for row in rows for role in row]


@pytest.mark.parametrize("kb", [False, True], ids=["connector", "collection"])
async def test_a_same_org_and_a_foreign_team_list_the_app_once_with_the_same_org_role(backend, kb: bool) -> None:
    _, _, ids = _world(kb)
    rows = [r for r in await _listed(backend, USER, ORG) if r["id"] == ids["mixed"]]
    assert len(rows) == 1
    assert rows[0]["userRole"] == "READER"
    assert await _role_rows(backend, ids["mixed"], kb) == [rows[0]["userRole"]]


async def test_a_user_of_another_org_lists_nothing_of_org_a(backend) -> None:
    for kb in (False, True):
        _, _, ids = _world(kb)
        gate = await backend.provider.get_knowledge_hub_access_context_v2(OTHER_ORG_USER, ORG)
        assert not set(ids.values()) & set(gate["gated_app_ids"])
        assert not {r["id"] for r in await _listed(backend, OTHER_ORG_USER, ORG)} & set(ids.values())


async def test_a_person_in_a_team_of_another_org_sees_that_orgs_app_only_when_asked_with_that_org(backend) -> None:
    """The predicates read the team's and the app's org, never the user's: the same user node, asked with org B, lists org B's app
    through the org B team; asked with org A, that app and everything of org B stay out."""
    as_b = {r["id"]: r["userRole"] for r in await _listed(backend, USER, ORG_B)}
    assert as_b == {MULTI_APP: "READER"}
    as_a = {r["id"] for r in await _listed(backend, USER, ORG)}
    assert MULTI_APP not in as_a


async def _content_role(backend, node_id: str, kind: str) -> list:
    """The role subquery of a record (``kind`` record) or a record group (``recordGroup``) for the user."""
    if isinstance(backend, _Neo4j):
        call = backend.provider._get_permission_role_cypher(kind, "node", "u")
        label = "Record" if kind == "record" else "RecordGroup"
        rows = await backend.provider.client.execute_query(
            f"MATCH (node:{label} {{id: $id}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"id": node_id, "user": USER, "org_id": ORG})
        return [r["permission_role"] for r in rows]
    fragment = backend.provider._get_permission_role_aql(kind, "node", "u")
    collection = "records" if kind == "record" else "recordGroups"
    rows = await backend._aql(
        f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {fragment} RETURN permission_role",
        {"node": f"{collection}/{node_id}", "user": USER})
    return [role for row in rows for role in row]


@pytest.mark.parametrize(("kind", "forged", "own"), [("record", REC, REC_OK), ("recordGroup", RG, RG_OK)])
async def test_a_team_of_another_org_gives_no_role_on_a_record_or_record_group(backend, kind: str, forged: str, own: str) -> None:
    assert await _content_role(backend, own, kind) == ["READER"]          # a team of the same org still grants
    assert await _content_role(backend, forged, kind) in ([None], [])
