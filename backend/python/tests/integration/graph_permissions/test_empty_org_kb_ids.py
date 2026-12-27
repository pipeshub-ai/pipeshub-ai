"""A request with no organisation reaches no collection and no record, even where a team and a collection both store "" (both graph engines).
"""

from __future__ import annotations

import pytest

from .test_kh_root_one_row_per_app import _Neo4j
from .unstamped_support import U_E, store_fixture

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_an_empty_organisation_reaches_no_collection_and_no_record(be) -> None:
    """A team and a collection that both store "" are not the same organisation: asking with "" or None gives nothing."""
    for org in ("", None):
        assert await be.provider._get_kb_virtual_ids(f"{U_E}-m", org) in ({}, [])
    if isinstance(be, _Neo4j):
        for org in ("", None):
            assert await be.provider._get_accessible_kb_ids(f"{U_E}-m", org) == []

