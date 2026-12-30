"""A left-over grant on a project's file collection ends before the person is back, on the PostgreSQL provider: the check every
store answers the same (tests/integration/graph_db/test_project_access_end_real_backends.py)."""
from __future__ import annotations

import pytest

from tests.integration.graph_db.test_project_access_end_real_backends import (
    check_a_handed_over_collection_stays_until_the_restore,
    check_project_access_ends,
)

from .test_kb_direct_grant_role_pg import world  # noqa: F401 - the fixture

pytestmark = pytest.mark.integration


async def test_a_left_over_project_grant_is_gone_before_the_person_is_back(world: tuple) -> None:  # noqa: F811
    await check_project_access_ends(world)


@pytest.mark.parametrize("created_by", ["reader", "both"], ids=["event-never-sent", "collection-created-by-an-editor"])
async def test_an_owner_restored_before_the_hand_over_has_their_files(world: tuple, created_by: str) -> None:  # noqa: F811
    await check_a_handed_over_collection_stays_until_the_restore(world, created_by=created_by)
