"""Small seeded worlds against an oracle of the app role table, on both graph engines.

Each world has a few users, teams and apps (connectors and collections) joined by random paths: own relation, link, direct grants, team
relations, team grants. For every user the root listing must show every app once, with the role the table gives, in a page of any size and with
the total equal to the distinct count. A user with no path to anything gets nothing. The seeds are fixed so a failure reproduces.
"""

from __future__ import annotations

import random
from typing import TYPE_CHECKING

import pytest

from .fixture_graph import KB, ORG, _node, app, authenticated_as, perm, user_app
from .test_kh_root_one_row_per_app import PREFIX, _Arango, _Neo4j

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

SEEDS_OWN_ORG = (7101, 7102, 7103)
# Worlds that also hold teams of another org (about 30 %) the users are forged into, with relations and grants to the apps: the oracle
# ignores them, so a team of another org that counted would show as a role the table does not give.
SEEDS_FOREIGN = (7201, 7202, 7203, 31047, 86583, 40358)
SEEDS = SEEDS_OWN_ORG + SEEDS_FOREIGN
ORG_B = "org-2"
N_USERS, N_TEAMS, N_APPS = 4, 4, 6
RANK = {"OWNER": 6, "WRITER": 3, "READER": 1}


def _highest(roles: list[str]) -> str | None:
    return max(roles, key=RANK.__getitem__, default=None)


def _world(seed: int) -> tuple[list[dict], list[dict], dict]:
    """Nodes, edges and the expected role of every (user, app) by the table."""
    rng = random.Random(seed)
    tag = f"{PREFIX}gen{seed}"
    users = [f"{tag}-u{i}" for i in range(N_USERS)] + [f"{tag}-nobody"]
    teams = [f"{tag}-t{i}" for i in range(N_TEAMS)]
    apps = [f"{tag}-a{i}" for i in range(N_APPS)]
    nodes = [_node("User", u, userId=f"{u}-m", email=f"{u}@example.com", fullName=u, isActive=True) for u in users]
    nodes += [_node("Teams", t, name=t) for t in teams]
    edges: list[dict] = []
    members = {u: [t for t in teams if rng.random() < 0.7] for u in users[:-1]}       # the last user is in no team
    for u, ts in members.items():
        edges += [perm(u, t) for t in ts]
    foreign_rng = random.Random(seed + 1)                       # a second stream: the draws above stay what they were
    if seed in SEEDS_FOREIGN:
        foreign = [f"{tag}-x{i}" for i in range(3)]
        nodes += [_node("Teams", t, orgId=ORG_B, name=t) for t in foreign]
        for u in users[:-1]:
            edges += [perm(u, t, role="WRITER") for t in foreign if foreign_rng.random() < 0.3]
    else:
        foreign = []
    expected: dict[tuple[str, str], str | None] = {}
    for a in apps:
        kb = rng.random() < 0.4
        creator = rng.choice(users[:-1]) if rng.random() < 0.5 else None
        extra = {"createdBy": f"{creator}-m"} if creator else {}
        nodes.append(app(a, a, connector=KB, app_group="Local Storage", scope="personal", **extra) if kb
                     else app(a, a, connector="ONEDRIVE", app_group="OneDrive", scope="team", **extra))
        team_rel = [t for t in teams if not kb and rng.random() < 0.6]            # teams holding the connector
        grants = {t: rng.choice(["READER", "WRITER", "OWNER"]) for t in teams if kb and rng.random() < 0.6}
        edges += [user_app(t, a) for t in team_rel]
        edges += [user_app(t, a) if not kb else perm(t, a, grant_type="TEAM", role="OWNER")
                  for t in foreign if foreign_rng.random() < 0.5]
        edges += [perm(t, a, grant_type="TEAM", role=r) for t, r in grants.items()]
        for u in users[:-1]:
            own = not kb and rng.random() < 0.3
            linked = not kb and rng.random() < 0.15
            direct = [rng.choice(["READER", "WRITER", "OWNER"]) for _ in range(rng.choice([0, 0, 1, 2]))]
            if own:
                edges.append(user_app(u, a))
            if linked:
                nodes.append(_node("User", f"{u}-src-{a}", email=f"{u}-{a}@example.com", fullName="source", isActive=True))
                edges.append(authenticated_as(u, f"{u}-src-{a}", a))
            edges += [perm(u, a, role=r) for r in direct[:1]]
            # a second direct edge to the same app cannot be seeded under a unique key on every store; one is the supported shape
            mine = set(members[u])
            team_kb = _highest(["WRITER" if r == "OWNER" else r for t, r in grants.items() if t in mine])
            direct_role = _highest(direct[:1])
            has_team_rel = bool(mine & set(team_rel))
            if not (own or linked) and not has_team_rel and direct_role is None and team_kb is None:
                role = None
            elif direct_role and team_kb and RANK[team_kb] > RANK[direct_role]:
                role = team_kb
            elif direct_role:
                role = direct_role
            elif team_kb:
                role = team_kb
            elif not (own or linked) and has_team_rel:
                role = "READER"
            else:
                role = "OWNER" if creator == u else "READER"
            expected[(u, a)] = role
    for a in apps:
        expected[(users[-1], a)] = None
    return nodes, edges, {"users": users, "apps": apps, "expected": expected}


@pytest.fixture(params=["neo4j", "arango"])
async def store(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    backend = (_Arango(arango_provider, arango_settings) if request.param == "arango"
               else _Neo4j(neo4j_provider, neo4j_settings))
    await backend.drop()
    all_nodes, all_edges = [], []
    for seed in SEEDS:
        nodes, edges, _ = _world(seed)
        all_nodes += nodes
        all_edges += edges
    await backend.load(all_nodes, all_edges)
    yield backend
    await backend.drop()


async def _page(provider, user: str, app_ids: list[str], **kwargs) -> dict:
    result = await provider.get_knowledge_hub_root_nodes_v2(user_key=user, org_id=ORG, user_app_ids=app_ids, **kwargs)
    return result["partitions"][0]


@pytest.mark.parametrize("seed", SEEDS)
async def test_every_user_sees_every_app_once_with_the_role_the_table_gives(store, seed: int) -> None:
    _, _, w = _world(seed)
    for user in w["users"]:
        root = await _page(store.provider, user, w["apps"], limit=100)
        got = {r["id"]: r["userRole"] for r in root["rows"]}
        assert len({r["id"] for r in root["rows"]}) == len(root["rows"]), user
        assert len(root["rows"]) == len(w["apps"]) == root["total"], user
        assert got == {a: w["expected"][(user, a)] for a in w["apps"]}, user


@pytest.mark.parametrize("seed", SEEDS)
async def test_pages_of_two_lose_and_repeat_nothing(store, seed: int) -> None:
    _, _, w = _world(seed)
    for user in w["users"][:-1]:
        seen: list[str] = []
        after = None
        total = None
        for _ in range(len(w["apps"])):
            page = await _page(store.provider, user, w["apps"], limit=2, after=after)
            if after is None:
                total = page["total"]
            seen += [r["id"] for r in page["rows"]]
            if not page["hasMore"]:
                break
            last = page["rows"][-1]
            after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        assert sorted(seen) == sorted(w["apps"]) and total == len(w["apps"]), user


@pytest.mark.parametrize("seed", SEEDS)
async def test_a_user_with_no_path_has_no_gated_app_and_no_role(store, seed: int) -> None:
    _, _, w = _world(seed)
    nobody = w["users"][-1]
    gate = await store.provider.get_knowledge_hub_access_context_v2(nobody, ORG)
    assert not set(gate["gated_app_ids"]) & set(w["apps"])
