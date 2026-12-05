"""The collection write gate and the grant writer count only principals of the collection's organization (both graph engines).

``get_user_kb_permission`` decides who may write into a collection. An org-A user forged into a team of org B (or into a team with
no org) must get nothing from that team's grants, and must keep the role a same-org path gives. ``create_kb_permissions`` is the
graph-level writer of a share: a team of another org, or one that does not exist, is written nowhere.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from app.core.org_context import OrgContext, bind

from .fixture_graph import ORG
from .org_scope_support import (
    B_KB,
    KB_FORGED,
    KB_MIX,
    KB_MIX2,
    KB_NULL,
    KB_OWN,
    KB_W,
    ORG_B,
    TA2,
    TB,
    TEMPTY,
    TMISS,
    TNULL,
    UA,
    store_fixture,
    team_edges_to,
)

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

pytestmark = pytest.mark.integration

be = store_fixture()


@pytest.mark.parametrize(("kb", "want"), [
    (KB_FORGED, None), (KB_NULL, None), (B_KB, None),          # held only by a team of another org or of none
    (KB_MIX, "READER"), (KB_MIX2, "READER"),                   # the same-org role, not the foreign WRITER / OWNER
    (KB_OWN, "WRITER"),                                        # a direct grant is untouched
])
async def test_the_kb_role_ignores_a_team_of_another_org(be, kb: str, want: str | None) -> None:
    assert await be.provider.get_user_kb_permission(kb, UA, org_id=ORG) == want


def _bound(org: str) -> AbstractContextManager[OrgContext]:
    return bind(OrgContext(org, None, "job", "job:g02", "t"))


async def test_the_grant_writer_writes_no_edge_for_a_team_of_another_org(be) -> None:
    with _bound(ORG):
        result = await be.provider.create_kb_permissions(KB_W, UA, [], [TB, TNULL, TMISS, TEMPTY, "no-such-team"], "READER")
    # the same answer as for an id that does not exist: nothing granted, nothing written
    assert result["success"] is True and result["grantedTeams"] == [] and result["grantedCount"] == 0, result
    assert await team_edges_to(be, KB_W) == []


async def test_the_grant_writer_still_grants_a_team_of_the_collections_org(be) -> None:
    with _bound(ORG):
        result = await be.provider.create_kb_permissions(KB_W, UA, [], [TA2, TB], "READER")
    assert result["grantedTeams"] == [TA2] and result["grantedCount"] == 1, result
    assert await team_edges_to(be, KB_W) == [TA2]


async def test_the_grant_writer_refuses_a_collection_that_is_not_of_the_request_org(be) -> None:
    """The request is org B's: the org-A collection is, for it, a collection that does not exist."""
    with _bound(ORG_B):
        result = await be.provider.create_kb_permissions(KB_W, UA, [], [TB, TA2], "READER")
    assert result["grantedTeams"] == [] and result["grantedCount"] == 0, result
    assert await team_edges_to(be, KB_W) == []


async def test_the_collection_list_roles_ignore_a_team_of_another_org(be) -> None:
    """The collections list shows each with the user's role: the same-org READER, not a foreign team's WRITER or OWNER, and no collection that only
    a team of another org (or of none) shares."""
    kbs = (await be.provider.list_user_knowledge_bases(UA, ORG, 0, 100))[0]
    roles = {kb["id"]: kb["userRole"] for kb in kbs}
    assert roles.get(KB_MIX) == "READER" and roles.get(KB_MIX2) == "READER" and roles.get(KB_OWN) == "WRITER"
    assert not {KB_FORGED, KB_NULL, B_KB} & set(roles)
