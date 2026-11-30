"""The entity access context's team branch requires the user to be of the request's organisation, as its direct and source-account
branches do: a user of org B forged into a team of org A gets none of that team's apps, whatever organisation the request names (both
graph engines).

Written by QA (G-02 round 4) from a probe that found the team branch admitting the team's org-A apps for an org-A request.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import perm
from .test_kh_root_one_row_per_app import _Arango, _Neo4j
from .unstamped_support import (
    APP_A,
    APP_E_A,
    APP_U_A,
    OA,
    OB,
    TA,
    UA_M,
    UB,
    UB_M,
    world,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    nodes, edges = world()
    edges.append(perm(UB, TA, role="OWNER"))                # the org-B user forged into the org-A team
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    store.name = request.param
    await store.drop()
    await store.load(nodes, edges)
    yield store
    await store.drop()


@pytest.mark.parametrize("org", [OA, OB], ids=["request_org_a", "request_org_b"])
async def test_a_user_of_another_org_in_an_org_a_team_gets_none_of_its_apps(be, org: str) -> None:
    ctx = await be.provider.get_entity_access_context(UB_M, org)
    got = set() if ctx is None else {a["id"] for a in ctx["apps"]}
    assert not got & {APP_A, APP_U_A, APP_E_A}, got


async def test_the_org_a_member_still_gets_the_teams_apps(be) -> None:
    ctx = await be.provider.get_entity_access_context(UA_M, OA)
    assert {APP_A, APP_U_A, APP_E_A} <= {a["id"] for a in ctx["apps"]}
