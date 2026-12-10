"""What a connector page reports per item, with a principal of another org on the same record (both graph engines).

The connector page (``get_knowledge_hub_connector_page_v3``) leaves ``userRole`` off every row below a connector: the service stamps it
on collection content only, and a caller reads a connector node's role from the context permissions (``include=permissions``). So
the foreign path must change neither the row set nor the role the page reports (null for the mixed record exactly as for one only
the user's own team holds), and the context permissions keep the highest same-org role.
"""

from __future__ import annotations

import pytest

from .fixture_graph import ORG
from .org_scope_support import A_OK, REC_CF, REC_CK, REC_MIX, UA, store_fixture

pytestmark = pytest.mark.integration

be = store_fixture()


async def _rows(be) -> dict[str, dict]:
    access = await be.provider.get_knowledge_hub_access_v3(user_key=UA, org_id=ORG)
    page = await be.provider.get_knowledge_hub_connector_page_v3(
        app_id=A_OK, org_id=ORG, grantee_ids=access["grantee_ids"], gated_app_ids=access["gated_app_ids"], granted_ids=None,
        user_key=UA, limit=50, flatten=True, include_scope=True, start_id=A_OK, start_type="app")
    return {r["id"]: r for r in page["rows"]}


async def test_a_foreign_path_changes_neither_the_rows_nor_the_item_role(be) -> None:
    rows = await _rows(be)
    assert REC_MIX in rows and REC_CK in rows                      # held by the user's own team (the mixed one also by a team of org B)
    assert REC_CF not in rows                                      # held only by a team of org B: no row
    assert rows[REC_MIX]["userRole"] == rows[REC_CK]["userRole"] is None


async def test_the_context_permissions_keep_the_same_org_role_on_the_mixed_record(be) -> None:
    ctx = await be.provider.get_knowledge_hub_context_permissions(UA, ORG, REC_MIX, parent_type="record")
    assert ctx["role"] == "READER"                                 # the team of org A reads, the team of org B (WRITER) does not count
    assert ctx["canEdit"] is False and ctx["canUpload"] is False
