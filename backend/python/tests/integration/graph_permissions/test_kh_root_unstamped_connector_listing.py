"""The Knowledge Hub root lists every connector of the organisation it is given, an unstamped one included (both graph engines).

A connector the orgId backfill has not reached carries no organisation and is linked to its organisation by the org relation. Given
the organisation's connectors, the root listing must show it (and count it) too: the rows and the total agree with the ids passed in. A connector linked to another organisation, to none or to both is not listed, even when its id is passed in.
"""

from __future__ import annotations

import pytest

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
    UA,
    store_fixture,
)

pytestmark = pytest.mark.integration

be = store_fixture()

OF_A = {APP_A, APP_U_A, APP_E_A}


async def _root(be, app_ids: list[str], limit: int = 50) -> dict:
    result = await be.provider.get_knowledge_hub_root_nodes_v2(user_key=UA, org_id=OA, user_app_ids=app_ids, limit=limit)
    assert len(result["partitions"]) == 1
    return result["partitions"][0]


async def test_the_root_lists_the_orgs_connectors_it_is_given_with_the_right_total(be) -> None:
    root = await _root(be, sorted(OF_A))            # the user's org-A connectors in the fixture, the unstamped APP_U_A among them
    assert {r["id"] for r in root["rows"]} == OF_A
    assert root["total"] == len(OF_A)


async def test_an_unstamped_connector_linked_to_the_org_alone_is_listed_as_a_row(be) -> None:
    root = await _root(be, [APP_U_A])
    assert [r["id"] for r in root["rows"]] == [APP_U_A] and root["total"] == 1


@pytest.mark.parametrize("app_id", [APP_U_B, APP_U_NONE, APP_U_AB, APP_B, APP_B_L_A])
async def test_a_connector_of_another_org_or_of_none_is_not_listed_even_when_passed_in(be, app_id: str) -> None:
    root = await _root(be, [APP_A, app_id])
    assert [r["id"] for r in root["rows"]] == [APP_A] and root["total"] == 1
