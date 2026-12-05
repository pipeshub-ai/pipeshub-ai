"""A collection read by a caller with no organisation bound gets no role: the org is never taken from the user's own node (both graph engines)."""

from __future__ import annotations

import pytest

from app.core.org_context import OrgContext, bind

from .fixture_graph import ORG
from .org_scope_support import KB_OWN, UA, store_fixture

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_an_unbound_read_of_a_collection_the_user_holds_is_denied(be) -> None:
    assert await be.provider.get_knowledge_base(KB_OWN, UA) is None


async def test_a_bound_read_of_the_same_collection_returns_it_with_the_role(be) -> None:
    with bind(OrgContext(ORG, None, "job", "job:g02", "t")):
        kb = await be.provider.get_knowledge_base(KB_OWN, UA)
    assert kb is not None and kb["id"] == KB_OWN and kb["userRole"] == "WRITER"
