"""The root listing and the context read hold to the request's organization on their own (both graph engines).

They are handed ids (the connector gate's, or a start node's) and must not trust them: an id whose app or collection is not of the request's
org is dropped from the listing and gives no role in the context read, whoever hands it in.
"""

from __future__ import annotations

import pytest

from .fixture_graph import ORG
from .org_scope_support import (
    A_FORGED,
    A_OK,
    B_APP,
    B_KB,
    KB_MIX,
    KB_OWN,
    UA,
    store_fixture,
)

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_the_listing_drops_ids_of_another_org(be) -> None:
    gate = await be.provider.get_knowledge_hub_access_context_v2(UA, ORG)
    ids = [*gate["gated_app_ids"], B_APP, B_KB]                                # the caller adds org B's connector and collection
    res = await be.provider.get_knowledge_hub_root_nodes_v2(user_key=UA, org_id=ORG, user_app_ids=ids, limit=100)
    part = res["partitions"][0]
    listed = {r["id"]: r["userRole"] for r in part["rows"]}
    assert B_APP not in listed and B_KB not in listed
    assert part["total"] == len(listed)
    assert listed[A_OK] == "READER" and listed[KB_MIX] == "READER" and listed[KB_OWN] == "WRITER"


@pytest.mark.parametrize("node", [B_APP, B_KB])
async def test_the_context_read_gives_no_role_on_another_orgs_app(be, node: str) -> None:
    """A node that is not of the request's org has no role at all (None), not even the READER a node of the org with no path reads as."""
    ctx = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, node, parent_type="app")
    assert ctx["role"] is None and not any(
        ctx[k] for k in ("canUpload", "canCreateFolders", "canEdit", "canDelete", "canManagePermissions")), ctx


async def test_an_app_of_the_org_with_no_path_still_reads_as_reader_with_no_capability(be) -> None:
    """Unchanged: only a team of another org reaches ``A_FORGED``, so the user has no path to it; it is of the request's org."""
    ctx = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, A_FORGED, parent_type="app")
    assert ctx["role"] == "READER" and not any(
        ctx[k] for k in ("canUpload", "canCreateFolders", "canEdit", "canDelete", "canManagePermissions")), ctx


async def test_the_context_read_still_answers_for_the_requests_own_org(be) -> None:
    owned = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, KB_OWN, parent_type="app")
    assert owned["role"] == "WRITER" and owned["canUpload"] is True
    shared = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, KB_MIX, parent_type="app")
    assert shared["role"] == "READER" and shared["canUpload"] is False
