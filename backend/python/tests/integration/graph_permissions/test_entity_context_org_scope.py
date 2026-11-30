"""The app and record-group sets a user reaches count only teams, groups and roles of the request's organization (both graph engines).

``get_entity_access_context`` feeds search filters and agents, ``get_user_app_ids`` and ``get_user_permission_app_ids`` feed the
Knowledge Hub: none of them may take a connector, collection or record group from a principal of another org.
"""

from __future__ import annotations

import pytest

from .fixture_graph import ORG
from .org_scope_support import (
    A_OK,
    A_X,
    A_Y,
    FOREIGN_OR_UNOWNED_APPS,
    GB,
    KB_MIX,
    KB_MIX2,
    KB_OWN,
    RB,
    REC_CF,
    REC_CG,
    REC_CK,
    REC_X,
    REC_X2,
    RG_FORGED,
    RG_GB,
    RG_MIX,
    TA,
    TB,
    UA,
    UA_M,
    store_fixture,
)
from .test_kh_root_one_row_per_app import _Neo4j

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_the_entity_access_context_apps_and_groups_are_the_same_org_ones(be) -> None:
    ctx = await be.provider.get_entity_access_context(UA_M, ORG)
    assert {a["id"] for a in ctx["apps"]} == {A_OK, KB_MIX, KB_MIX2, KB_OWN}
    groups = set(ctx["record_group_ids"])
    assert RG_MIX in groups                                                    # the same-org team's grant
    assert not groups & {RG_FORGED, RG_GB}                                     # held only by a team / group of org B


async def test_the_user_app_ids_are_the_same_org_ones(be) -> None:
    assert sorted(await be.provider.get_user_app_ids(UA, org_id=ORG)) == [A_OK]


async def test_the_user_permission_app_ids_are_the_same_org_ones(be) -> None:
    got = set(await be.provider.get_user_permission_app_ids(UA, ORG))
    assert {KB_MIX, KB_MIX2, KB_OWN} <= got and not got & FOREIGN_OR_UNOWNED_APPS


async def test_the_gated_apps_are_the_same_org_ones(be) -> None:
    got = set(await be.provider.get_user_app_ids(UA, org_id=ORG)) | {a.get("id") or a.get("_key") for a in await be.provider.get_user_apps(UA)}
    assert not got & FOREIGN_OR_UNOWNED_APPS


async def _external_grant(be, app_id: str) -> bool:
    if isinstance(be, _Neo4j):
        rows = await be.provider.client.execute_query(
            f"MATCH (u:User {{id: $u}}) MATCH (app:App {{id: $a}}) RETURN {be.provider._external_grant_exists_cypher('u', 'app')} AS ok",
            parameters={"u": UA, "a": app_id})
        return bool(rows[0]["ok"])
    rows = await be._aql(
        f"LET u = DOCUMENT('users', @u) LET app = DOCUMENT('apps', @a) RETURN {be.provider._external_grant_exists_aql('u._id', 'app._key')}",
        {"u": UA, "a": app_id})
    return bool(rows[0])


async def test_a_grant_through_a_foreign_principal_does_not_keep_an_external_collaborator(be) -> None:
    """The reaper drops the edge that admits a collaborator when no grant is left: grants held through teams and groups of another org are none."""
    assert await _external_grant(be, A_Y) is True                       # a team of the same org holds a record of the connector
    assert await _external_grant(be, A_X) is False                      # only a team and a group of org B do


async def test_the_team_scoped_app_ids_are_the_same_org_ones(be) -> None:
    if isinstance(be, _Neo4j):
        got = await be.provider._get_user_accessible_team_app_ids(UA_M, org_id=ORG)
    else:
        got = await be.provider._get_user_accessible_team_app_keys(UA_M, org_id=ORG)
    assert sorted(got) == [A_OK]


async def test_the_knowledge_hub_v3_grants_leave_out_a_foreign_principal_and_a_source_account_in_one(be) -> None:
    """The access read hands over the user's grantees and the records granted to them; a team of org B that the user, or the source account the user
    authenticated a connector as, sits in contributes neither itself nor what it holds."""
    access = await be.provider.get_knowledge_hub_access_v3(UA, ORG)
    seen = repr(access)
    assert REC_CK in seen                                                # a team of the same org still contributes
    for foreign in (TB, GB, RB, REC_CF, REC_CG, REC_X, REC_X2):
        assert foreign not in seen, foreign


async def test_the_v3_connector_helpers_leave_out_foreign_holders(be) -> None:
    if not isinstance(be, _Neo4j):
        return                                                           # ArangoDB reads these through get_knowledge_hub_access_v3 above
    grantees = await be.provider._kh_v3_connector_grantees(UA, A_OK, None)
    holders, ids = await be.provider._kh_v3_cross_read(UA, [A_OK, A_X], None)
    flat = [h for h, _ in holders] + grantees + ids
    for foreign in (TB, GB, RB, REC_CF, REC_CG, REC_X, REC_X2):
        assert foreign not in flat, foreign
    assert TA in grantees
