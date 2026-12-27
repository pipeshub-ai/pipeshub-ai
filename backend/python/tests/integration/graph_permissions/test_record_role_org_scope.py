"""A record's or record group's role counts only teams, groups and roles of the content's organization (both graph engines).

The role walk is the badge the listing shows. Content held READER by a same-org team and WRITER by a team, group or role of org B shows
READER; content only a foreign principal holds shows no role.
"""

from __future__ import annotations

import pytest

from .fixture_graph import ORG
from .org_scope_support import (
    A_G1,
    A_G2,
    REC_GF,
    REC_GN,
    REC_GRP,
    REC_MIX,
    REC_RN,
    REC_ROLE,
    RG_FORGED,
    RG_GB,
    RG_GRP,
    RG_MIX,
    RG_ROLE,
    UA,
    UA_M,
    role_walk,
    store_fixture,
)

pytestmark = pytest.mark.integration

be = store_fixture()


@pytest.mark.parametrize(("kind", "node"), [
    ("record", REC_MIX), ("record", REC_GRP), ("record", REC_ROLE),
    ("recordGroup", RG_MIX), ("recordGroup", RG_GRP), ("recordGroup", RG_ROLE),
])
async def test_a_foreign_principal_does_not_raise_the_role(be, kind: str, node: str) -> None:
    assert await role_walk(be, kind, node) == ["READER"]


@pytest.mark.parametrize("node", [RG_FORGED, RG_GB])
async def test_a_group_of_only_a_foreign_principal_gives_no_role(be, node: str) -> None:
    assert await role_walk(be, "recordGroup", node) in ([None], [])


@pytest.mark.parametrize(("node", "want"), [(REC_GN, "WRITER"), (REC_RN, "WRITER"), (REC_GF, "READER")])
async def test_a_group_or_role_with_no_org_counts_only_for_a_connector_of_the_content_org(be, node: str, want: str) -> None:
    """GN and RN carry no orgId but belong to a connector of org A: their WRITER grant stays. GF belongs to a connector of org B: refused."""
    kind = "record"
    assert await role_walk(be, kind, node) == [want]


@pytest.mark.parametrize(("node", "want"), [(REC_GRP, "READER"), (REC_ROLE, "READER"), (REC_MIX, "READER")])
async def test_the_record_details_name_only_a_same_org_principal(be, node: str, want: str) -> None:
    """``check_record_access_with_details`` names how access was granted: the same-org team's READER, not a foreign group, role or team's WRITER."""
    details = await be.provider.check_record_access_with_details(UA_M, ORG, node)
    assert details is not None and details["permissions"][0]["relationship"] == want


async def test_the_gate_admits_a_connector_held_by_an_unstamped_group_of_an_org_connector_only(be) -> None:
    gate = await be.provider.get_knowledge_hub_access_context_v2(UA, ORG)
    assert A_G1 in gate["gated_app_ids"] and A_G2 not in gate["gated_app_ids"]
