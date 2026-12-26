"""The Knowledge Hub gate requires the user to be of the request's organisation, as the entity access context now does: a user of
org B forged into a team of org A passes the gate for none of that team's apps, whatever organisation the request names (both graph
engines). The gate feeds the root listing and the connector list of ``get_user_apps``.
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
    UA,
    UB,
    world,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration
OF_A = {APP_A, APP_U_A, APP_E_A}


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


async def _gated(be, user: str, org: str) -> set[str]:
    got = await be.provider.get_knowledge_hub_access_context_v2(user, org)
    return set(got.get("gated_app_ids") or [])


@pytest.mark.parametrize("org", [OA, OB], ids=["request_org_a", "request_org_b"])
async def test_a_user_of_another_org_in_an_org_a_team_passes_the_gate_for_none_of_its_apps(be, org: str) -> None:
    got = await _gated(be, UB, org)
    assert not got & OF_A, got


async def test_the_org_a_member_still_passes_the_gate_for_the_teams_apps(be) -> None:
    assert await _gated(be, UA, OA) & OF_A
