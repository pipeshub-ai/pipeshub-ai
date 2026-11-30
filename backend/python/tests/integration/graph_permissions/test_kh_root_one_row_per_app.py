"""The Knowledge Hub root lists each app once, however many paths give the user access, on both backends.

The role walk of an app ran one row per team path (a team the user is in that holds a
``USER_APP_RELATION`` to the app), so a user in two such teams saw the connector twice, and the
copies counted toward the page limit and the total. Every case below builds one app with several
paths to the user and asserts exactly one row, with the role the walk gives a single path.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from .fixture_graph import KB, ORG, _node, app, authenticated_as, perm, user_app
from .loaders import EDGE_TARGETS, NODE_TARGETS, load_into_arango, load_into_neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

PREFIX = "dup-"


@dataclass
class Case:
    """One app and the ways ``<id>-u`` reaches it."""

    id: str
    expected: str | None
    kb: bool = False
    admin: bool = False
    scope: str = "team"
    creator: bool = False
    own: bool = False                       # the user's own USER_APP_RELATION
    linked: bool = False                    # AUTHENTICATED_AS the connector
    team_paths: int = 0                     # teams the user is in that hold USER_APP_RELATION to the app
    direct: list[str] = field(default_factory=list)                 # direct PERMISSION edges (roles)
    kb_teams: list[tuple[str, str]] = field(default_factory=list)   # (role in team, role of the team's grant)
    stranger_teams: int = 0                 # teams holding the app that the user is not in


CASES = [
    # --- connector: team paths only -------------------------------------------------------------
    Case("one-team", "READER", team_paths=1),
    Case("two-teams", "READER", team_paths=2),
    Case("three-teams", "READER", team_paths=3),
    Case("two-teams-admin", "EDITOR", team_paths=2, admin=True),
    Case("everyone-and-one-team", "READER", team_paths=2),
    # --- connector: own relation plus team paths ------------------------------------------------
    Case("own-one-team", "READER", own=True, team_paths=1),
    Case("own-two-teams", "READER", own=True, team_paths=2),
    Case("shared-personal-two-teams", "OWNER", own=True, creator=True, scope="personal", team_paths=2),
    Case("shared-team-scope-two-teams-creator", "OWNER", own=True, creator=True, team_paths=2),
    Case("own-two-teams-admin-team-scope", "EDITOR", own=True, admin=True, team_paths=2),
    Case("own-two-teams-admin-personal", "OWNER", own=True, admin=True, scope="personal", team_paths=2),
    Case("linked-two-teams", "READER", linked=True, team_paths=2),
    Case("linked-two-teams-admin", "OWNER", linked=True, admin=True, scope="personal", team_paths=2),
    # --- connector: a direct grant wins -----------------------------------------------------------
    Case("direct-writer-two-teams", "WRITER", direct=["WRITER"], team_paths=2),
    Case("three-teams-direct-linked", "WRITER", direct=["WRITER"], linked=True, own=True, team_paths=3),
    Case("two-direct-edges-two-teams", "WRITER", direct=["READER", "WRITER"], team_paths=2),
    # the other way round: the highest grant wins whichever edge was written first
    Case("two-direct-edges-reversed", "WRITER", direct=["WRITER", "READER"], team_paths=2),
    # --- collections ----------------------------------------------------------------------------
    Case("kb-direct-owner", "OWNER", kb=True, direct=["OWNER"]),
    Case("kb-direct-owner-two-team-grants", "OWNER", kb=True, direct=["OWNER"], kb_teams=[("READER", "READER"), ("WRITER", "WRITER")]),
    Case("kb-direct-reader-two-team-grants", "WRITER", kb=True, direct=["READER"], kb_teams=[("READER", "READER"), ("WRITER", "WRITER")]),
    Case("kb-direct-writer-team-reader", "WRITER", kb=True, direct=["WRITER"], kb_teams=[("OWNER", "READER"), ("READER", "READER")]),
    Case("kb-two-team-grants", "WRITER", kb=True, kb_teams=[("READER", "READER"), ("READER", "WRITER")]),
    Case("kb-two-team-grants-reader", "READER", kb=True, kb_teams=[("WRITER", "READER"), ("READER", "READER")]),
    Case("kb-owner-grant-is-capped", "WRITER", kb=True, kb_teams=[("READER", "OWNER"), ("READER", "READER")]),
    Case("kb-one-team-grant", "WRITER", kb=True, kb_teams=[("READER", "WRITER")]),
    # --- no access ------------------------------------------------------------------------------
    Case("stranger-teams", None, stranger_teams=2),
    Case("kb-stranger-teams", None, kb=True, stranger_teams=2),
]


# An administrator is a user with a role: ArangoDB's user schema has no such field, so these run on Neo4j (and PostgreSQL).
ADMIN_CASES = [c for c in CASES if c.admin]
CASES = [c for c in CASES if not c.admin]


def _ids(case: Case) -> dict[str, str]:
    base = f"{PREFIX}{case.id}"
    return {"user": f"{base}-u", "app": f"{base}-app", "source": f"{base}-su"}


def _graph(cases: list[Case]) -> tuple[list[dict], list[dict]]:
    nodes: list[dict] = []
    edges: list[dict] = []
    for c in cases:
        ids = _ids(c)
        base = f"{PREFIX}{c.id}"
        user_props = {"userId": f"{base}-m", "email": f"{base}@example.com", "fullName": c.id, "isActive": True}
        if c.admin:
            user_props["role"] = "ADMIN"
        nodes.append(_node("User", ids["user"], **user_props))
        extra = {"createdBy": user_props["userId"]} if c.creator else {}
        nodes.append(
            app(ids["app"], c.id, connector=KB, app_group="Local Storage", scope="personal", **extra) if c.kb
            else app(ids["app"], c.id, connector="ONEDRIVE", app_group="OneDrive", scope=c.scope, **extra)
        )
        if c.own:
            edges.append(user_app(ids["user"], ids["app"]))
        if c.linked:
            nodes.append(_node("User", ids["source"], email=f"{base}-src@example.com", fullName="source", isActive=True))
            edges.append(authenticated_as(ids["user"], ids["source"], ids["app"]))
        for i in range(c.team_paths):
            team = f"{base}-t{i}"
            nodes.append(_node("Teams", team, name=team))
            edges += [perm(ids["user"], team), user_app(team, ids["app"])]
        for i, (member_role, grant_role) in enumerate(c.kb_teams):
            team = f"{base}-g{i}"
            nodes.append(_node("Teams", team, name=team))
            edges += [perm(ids["user"], team, role=member_role), perm(team, ids["app"], grant_type="TEAM", role=grant_role)]
        for i in range(c.stranger_teams):
            team = f"{base}-s{i}"
            nodes.append(_node("Teams", team, name=team))
            edges.append(user_app(team, ids["app"]) if not c.kb else perm(team, ids["app"], grant_type="TEAM", role="READER"))
        for i, role in enumerate(c.direct):
            if i == 0:
                edges.append(perm(ids["user"], ids["app"], role=role))
            else:
                # A second direct edge to the same app: the stores allow it, the writers do not make it.
                edges.append({**perm(ids["user"], ids["app"], role=role), "dup": True})
    return nodes, edges


class _Store:
    def __init__(self, provider, settings: dict) -> None:
        self.provider, self.settings = provider, settings


class _Neo4j(_Store):
    async def load(self, nodes: list[dict], edges: list[dict]) -> None:
        await load_into_neo4j(self.settings, nodes, [{k: v for k, v in e.items() if k != "dup"} for e in edges])

    async def drop(self) -> None:
        await self.provider.client.execute_query(f"MATCH (n) WHERE n.id STARTS WITH '{PREFIX}' DETACH DELETE n")

    async def role_rows(self, kind: str, case: Case) -> list:
        """The raw rows the role subquery returns for the app: one per app, whatever the paths."""
        ids = _ids(case)
        call = self.provider._get_permission_role_cypher(kind, "node", "u")
        rows = await self.provider.client.execute_query(
            f"MATCH (node:App {{id: $app}}) MATCH (u:User {{id: $user}}) {call} RETURN permission_role",
            parameters={"app": ids["app"], "user": ids["user"], "org_id": ORG},
        )
        return [r["permission_role"] for r in rows]


class _Arango(_Store):
    async def _aql(self, query: str, bind: dict) -> list:
        return await self.provider.http_client.execute_aql(query, bind) or []

    async def load(self, nodes: list[dict], edges: list[dict]) -> None:
        plain = [e for e in edges if not e.get("dup")]
        await load_into_arango(self.settings, nodes, plain)
        kinds = {n["id"]: n["kind"] for n in nodes}
        for e in (e for e in edges if e.get("dup")):
            doc = {"_from": f"{NODE_TARGETS[kinds[e['from']]]}/{e['from']}", "_to": f"apps/{e['to']}", **e["props"]}
            await self._aql("INSERT @doc IN @@c", {"doc": doc, "@c": EDGE_TARGETS[e["type"]]})

    async def drop(self) -> None:
        for edges in sorted(set(EDGE_TARGETS.values())):     # every collection a world writes (belongsTo, orgAppRelation... too), as DETACH DELETE
            await self._aql(
                f"FOR e IN @@c FILTER CONTAINS(e._from, '/{PREFIX}') OR CONTAINS(e._to, '/{PREFIX}') REMOVE e IN @@c",
                {"@c": edges},
            )
        for collection in set(NODE_TARGETS.values()):
            await self._aql(f"FOR d IN @@c FILTER STARTS_WITH(d._key, '{PREFIX}') REMOVE d IN @@c", {"@c": collection})

    async def role_rows(self, kind: str, case: Case) -> list:
        ids = _ids(case)
        fragment = self.provider._get_permission_role_aql(kind, "node", "u")
        rows = await self._aql(
            f"LET node = DOCUMENT(@node) LET u = DOCUMENT('users', @user) {fragment} RETURN permission_role",
            {"node": f"apps/{ids['app']}", "user": ids["user"]},
        )
        # The subquery is a LET: its one row is a list of the roles it returned.
        return [role for row in rows for role in row]


@pytest.fixture(params=["neo4j", "arango"])
async def store(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    backend = (_Arango(arango_provider, arango_settings) if request.param == "arango"
               else _Neo4j(neo4j_provider, neo4j_settings))
    await backend.drop()
    await backend.load(*_graph(CASES))
    yield backend
    await backend.drop()


@pytest.fixture
async def admin_store(neo4j_provider, neo4j_settings) -> AsyncIterator:
    backend = _Neo4j(neo4j_provider, neo4j_settings)
    await backend.drop()
    await backend.load(*_graph(ADMIN_CASES))
    yield backend
    await backend.drop()


async def _root(store, case: Case, **kwargs) -> dict:
    ids = _ids(case)
    result = await store.provider.get_knowledge_hub_root_nodes_v2(
        user_key=ids["user"], org_id=ORG, user_app_ids=[ids["app"]], limit=kwargs.pop("limit", 50), **kwargs)
    assert len(result["partitions"]) == 1
    return result["partitions"][0]


async def _assert_root_lists_once(store, case: Case) -> None:
    root = await _root(store, case)
    assert [r["id"] for r in root["rows"]] == [_ids(case)["app"]]
    assert root["rows"][0]["userRole"] == case.expected
    assert root["total"] == 1


async def _assert_one_role_row(store, case: Case) -> None:
    """The same property one level down, for every caller of the role walk."""
    assert await store.role_rows("kb" if case.kb else "app", case) == [case.expected]


async def _assert_context_role(store, case: Case) -> None:
    """A pin, not a regression test for the duplicate rows: the context read takes the first row of the role walk, and the rows of a
    duplicated walk all carried the same role, so this read could not show the duplicates. It pins the role the read gives per case
    (the two-direct-edges cases are the exception: the highest grant is what the walk now returns, in whatever order the edges come)."""
    ids = _ids(case)
    context = await store.provider.get_knowledge_hub_context_permissions(
        ids["user"], ORG, ids["app"], parent_type="app")
    assert context["role"] == case.expected


def _context_cases(cases: list[Case]) -> list[Case]:
    return [c for c in cases if not c.kb and c.expected is not None]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
async def test_the_root_lists_the_app_once_with_the_single_path_role(store, case: Case) -> None:
    await _assert_root_lists_once(store, case)


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.id)
async def test_the_role_subquery_returns_one_row_per_app(store, case: Case) -> None:
    await _assert_one_role_row(store, case)


@pytest.mark.parametrize("case", _context_cases(CASES), ids=lambda c: c.id)
async def test_the_context_permissions_of_an_app_read_the_same_role(store, case: Case) -> None:
    await _assert_context_role(store, case)


@pytest.mark.parametrize("case", ADMIN_CASES, ids=lambda c: c.id)
async def test_an_administrator_with_several_paths_sees_the_app_once_in_the_role_the_walk_gives(admin_store, case: Case) -> None:
    await _assert_root_lists_once(admin_store, case)
    await _assert_one_role_row(admin_store, case)
    await _assert_context_role(admin_store, case)


async def test_a_duplicated_app_id_in_the_gate_lists_once(store) -> None:
    case = next(c for c in CASES if c.id == "two-teams")
    ids = _ids(case)
    result = await store.provider.get_knowledge_hub_root_nodes_v2(
        user_key=ids["user"], org_id=ORG, user_app_ids=[ids["app"], ids["app"]], limit=50)
    root = result["partitions"][0]
    assert [r["id"] for r in root["rows"]] == [ids["app"]] and root["total"] == 1


# --- paging -------------------------------------------------------------------------------------

N_APPS = 4
PAGING_USER = f"{PREFIX}page-u"


def _paging_graph() -> tuple[list[dict], list[dict]]:
    nodes = [_node("User", PAGING_USER, userId=f"{PREFIX}page-m", email="page@example.com", fullName="Page", isActive=True)]
    edges: list[dict] = []
    for i in range(N_APPS):
        a = f"{PREFIX}page-app-{i}"
        nodes.append(app(a, f"Connector {i}", connector="ONEDRIVE", app_group="OneDrive", scope="team"))
        for t in range(2 + i % 2):
            team = f"{a}-t{t}"
            nodes.append(_node("Teams", team, name=team))
            edges += [perm(PAGING_USER, team), user_app(team, a)]
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def paging_store(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    backend = (_Arango(arango_provider, arango_settings) if request.param == "arango"
               else _Neo4j(neo4j_provider, neo4j_settings))
    await backend.drop()
    await backend.load(*_paging_graph())
    yield backend
    await backend.drop()


async def test_paging_counts_each_app_once_and_loses_none(paging_store) -> None:
    """N apps, each with two or three team paths, a page of N-1: the total is N, the first page
    N-1 distinct apps with more to come, and the next page the one left."""
    app_ids = [f"{PREFIX}page-app-{i}" for i in range(N_APPS)]
    prov = paging_store.provider

    def fetch(**kw: Any) -> Any:  # noqa: ANN401
        return prov.get_knowledge_hub_root_nodes_v2(
            user_key=PAGING_USER, org_id=ORG, user_app_ids=app_ids, limit=N_APPS - 1, **kw)

    first = (await fetch())["partitions"][0]
    assert first["total"] == N_APPS
    assert [r["id"] for r in first["rows"]] == app_ids[:N_APPS - 1]
    assert first["hasMore"] is True

    last = first["rows"][-1]
    second = (await fetch(after={"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}))["partitions"][0]
    assert [r["id"] for r in second["rows"]] == app_ids[N_APPS - 1:]
    assert second["hasMore"] is False
    assert second["total"] is None
