"""The user's app ids and the entity access context take an app the orgId backfill has not reached when it is linked to the request's
organisation alone, in the direct, source-account and team branches; nothing else (both graph engines).

Users: UA reaches the apps through the team TA, UD through direct relations, UL by authenticating them as a source account (all of org A).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from .fixture_graph import _node, authenticated_as, user_app
from .test_kh_root_one_row_per_app import _Arango, _Neo4j
from .unstamped_support import (
    APP_A,
    APP_B,
    APP_B_L_A,
    APP_E_A,
    APP_U_A,
    APP_U_AB,
    APP_U_B,
    APP_U_NONE,
    OA,
    OB,
    SRC,
    TA,
    UA,
    UA_M,
    UB,
    UB_M,
    P,
    world,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

UD, UD_M = f"{P}ud", f"{P}ud-m"
UL, UL_M = f"{P}ul", f"{P}ul-m"
APP_U_AA = f"{P}app-u-aa"                         # unstamped, linked to org A by two edges: still org A's alone (distinct orgs, not edges, count)
APPS = (APP_A, APP_U_A, APP_E_A, APP_U_B, APP_U_NONE, APP_U_AB, APP_B, APP_B_L_A, APP_U_AA)
OF_ORG_A = {APP_A, APP_U_A, APP_E_A, APP_U_AA}       # stamped with A, or unstamped and linked to A alone


def _world() -> tuple[list[dict], list[dict]]:
    nodes, edges = world()
    nodes += [_node("User", UD, orgId=OA, userId=UD_M, email="ud@example.com", fullName="Ud", isActive=True),
              _node("User", UL, orgId=OA, userId=UL_M, email="ul@example.com", fullName="Ul", isActive=True),
              _node("App", APP_U_AA, with_org=False, name=APP_U_AA, type="ONEDRIVE", appGroup="OneDrive", scope="team", isActive=True, createdAtTimestamp=1)]
    edges += [user_app(UD, a) for a in APPS] + [authenticated_as(UL, SRC, a) for a in APPS] + [user_app(TA, APP_U_AA)]
    # two links from org A (distinct timestamps, so neither store folds them into one)
    edges += [{"type": "ORG_APP_RELATION", "from": OA, "to": APP_U_AA, "props": {"createdAtTimestamp": ts}} for ts in (1_700_000_000_000, 1_700_000_000_001)]
    return nodes, edges


@pytest.fixture(params=["neo4j", "arango"])
async def be(request, neo4j_provider, neo4j_settings, arango_provider, arango_settings) -> AsyncIterator:
    store = _Arango(arango_provider, arango_settings) if request.param == "arango" else _Neo4j(neo4j_provider, neo4j_settings)
    store.name = request.param
    await store.drop()
    await store.load(*_world())
    yield store
    await store.drop()


@pytest.mark.parametrize("user", [UA, UD, UL], ids=["team", "direct", "source_account"])
async def test_the_user_app_ids_hold_the_apps_of_the_org_stamped_or_linked_to_it_alone(be, user: str) -> None:
    got = set(await be.provider.get_user_app_ids(user, org_id=OA))
    assert got == OF_ORG_A                                     # org B, no org, both orgs, and the org-B-stamped one linked to A: refused


@pytest.mark.parametrize("user", [UA, UD, UL], ids=["team", "direct", "source_account"])
async def test_the_user_app_ids_hold_no_unstamped_app_of_another_org_none_or_both(be, user: str) -> None:
    got = set(await be.provider.get_user_app_ids(user, org_id=OA))
    assert not got & {APP_U_B, APP_U_NONE, APP_U_AB, APP_B, APP_B_L_A}


@pytest.mark.parametrize("org", [None, ""])
async def test_the_user_app_ids_with_no_org_are_empty(be, org) -> None:
    assert await be.provider.get_user_app_ids(UD, org_id=org) == []


async def test_a_user_of_another_org_keeps_the_org_a_apps_out_of_the_user_app_ids(be) -> None:
    assert await be.provider.get_user_app_ids(UB, org_id=OA) == []


@pytest.mark.parametrize("user_m", [UA_M, UD_M, UL_M], ids=["team", "direct", "source_account"])
async def test_the_entity_access_context_holds_the_apps_of_the_org_stamped_or_linked_to_it_alone(be, user_m: str) -> None:
    ctx = await be.provider.get_entity_access_context(user_m, OA)
    assert {a["id"] for a in ctx["apps"]} == OF_ORG_A


async def test_the_entity_access_context_of_a_user_of_another_org_holds_no_org_a_app(be) -> None:
    ctx = await be.provider.get_entity_access_context(UB_M, OA)
    assert ctx is None or not {a["id"] for a in ctx["apps"]}
    ctx = await be.provider.get_entity_access_context(UB_M, OB)
    assert ctx is None or not {a["id"] for a in ctx["apps"]} & {APP_A, APP_U_A, APP_E_A}
