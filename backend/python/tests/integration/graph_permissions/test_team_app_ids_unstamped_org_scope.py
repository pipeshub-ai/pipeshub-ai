"""An app the orgId backfill has not reached belongs to the one organisation ``ORG_APP_RELATION`` links it to: a member of a team of that
organisation lists it, nobody else does, and an app stamped with another organisation stays refused (both graph engines).
"""

from __future__ import annotations

import pytest

from .test_kh_root_one_row_per_app import _Neo4j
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
    UA_M,
    UB_M,
    store_fixture,
)

pytestmark = pytest.mark.integration

be = store_fixture()


async def _team_apps(be, user_m: str, org: str | None) -> list[str]:
    if isinstance(be, _Neo4j):
        return sorted(await be.provider._get_user_accessible_team_app_ids(user_m, org_id=org))
    return sorted(await be.provider._get_user_accessible_team_app_keys(user_m, org_id=org))


async def test_a_team_member_lists_an_unstamped_app_linked_to_the_org(be) -> None:
    assert await _team_apps(be, UA_M, OA) == sorted([APP_A, APP_U_A, APP_E_A])


async def test_an_unstamped_app_of_another_org_or_of_none_is_not_listed(be) -> None:
    got = set(await _team_apps(be, UA_M, OA))
    assert not got & {APP_U_B, APP_U_NONE, APP_U_AB}            # linked to org B, to no org, to both
    assert APP_B not in got and APP_B_L_A not in got            # stamped with org B (one of them also linked to org A)


async def test_no_organisation_lists_no_team_app(be) -> None:
    assert await _team_apps(be, UA_M, None) == []
    assert await _team_apps(be, UA_M, "") == []
    assert await _team_apps(be, UB_M, OA) == []                  # a user of org B asking for org A
