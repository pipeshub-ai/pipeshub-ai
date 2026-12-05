"""A group grant on an unstamped app's records counts only when the group is of the app's organisation; an empty organisation is the
organisation of nothing; the reaper removes nothing of an app with no organisation (both graph engines).
"""

from __future__ import annotations

import pytest

from .test_kh_root_one_row_per_app import _Neo4j
from .unstamped_support import (
    APP_E_A,
    APP_E_ONLY,
    APP_U_A,
    PRINC_A,
    PRINC_B,
    PRINC_E,
    store_fixture,
)

pytestmark = pytest.mark.integration

be = store_fixture()


async def _external_grant(be, principal: str, app_id: str) -> bool:
    if isinstance(be, _Neo4j):
        rows = await be.provider.client.execute_query(
            f"MATCH (u:User {{id: $u}}) MATCH (app:App {{id: $a}}) RETURN {be.provider._external_grant_exists_cypher('u', 'app')} AS ok",
            parameters={"u": principal, "a": app_id})
        return bool(rows[0]["ok"])
    rows = await be._aql(
        f"LET u = DOCUMENT('users', @u) LET app = DOCUMENT('apps', @a) RETURN {be.provider._external_grant_exists_aql('u._id', 'app._key')}",
        {"u": principal, "a": app_id})
    return bool(rows[0])


async def test_a_grant_through_an_unstamped_group_of_the_apps_own_org_still_counts(be) -> None:
    assert await _external_grant(be, PRINC_A, APP_U_A) is True


async def test_a_grant_through_an_unstamped_group_of_another_org_does_not_count_on_an_unstamped_app(be) -> None:
    """GRP_B (connector stores "", linked to org B) holds a record of the unstamped org-A app: with "" on both sides the old comparison said yes."""
    assert await _external_grant(be, PRINC_B, APP_U_A) is False
    assert await _external_grant(be, PRINC_B, APP_E_A) is False      # the app stores "" and is linked to org A


async def test_an_app_with_no_resolvable_org_keeps_no_grant_through_a_group(be) -> None:
    assert await _external_grant(be, PRINC_E, APP_E_ONLY) is False


async def test_the_reaper_removes_nothing_of_an_app_with_no_org(be) -> None:
    """An app that has no organisation answers no group grant, so the reaper must not read that as "no grant left"."""
    be.provider._reap_horizon_ms = lambda: 1
    await be.provider.reap_stale_external_app_relations(APP_E_ONLY)
    if isinstance(be, _Neo4j):
        rows = await be.provider.client.execute_query(
            "MATCH (:User {id: $u})-[r:USER_APP_RELATION]->(:App {id: $a}) RETURN count(r) AS n", parameters={"u": PRINC_E, "a": APP_E_ONLY})
        assert rows[0]["n"] == 1
    else:
        rows = await be._aql("FOR e IN userAppRelation FILTER e._from == @f AND e._to == @t RETURN 1", {"f": f"users/{PRINC_E}", "t": f"apps/{APP_E_ONLY}"})
        assert rows == [1]
