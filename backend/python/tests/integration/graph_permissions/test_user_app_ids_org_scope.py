"""The direct and the source-account branches of the user's app ids need the user to be of the organisation (both graph engines).
"""

from __future__ import annotations

import pytest

from .unstamped_support import APP_A, OA, OB, UB, store_fixture

pytestmark = pytest.mark.integration

be = store_fixture()


async def test_a_user_of_another_org_reaches_no_app_of_org_a_directly_or_through_a_source_account(be) -> None:
    """The org-B user holds a direct relation to an org-A app and authenticated it as a source account: asked for org A, nothing."""
    assert await be.provider.get_user_app_ids(UB, org_id=OA) == []
    assert APP_A not in await be.provider.get_user_app_ids(UB, org_id=OB)
