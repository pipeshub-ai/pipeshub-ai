"""The context read of an app the orgId backfill has not reached, for a user with no path to it (both graph engines).

The app's organisation is the one linked to it by the organisation relation, as everywhere else: a user of that organisation reads it
with no capability, and a user of another organisation reads no role.
"""

from __future__ import annotations

import pytest

from .unstamped_support import (
    APP_E_A,
    APP_U_A,
    APP_U_AB,
    APP_U_B,
    OA,
    OB,
    PRINC_A,
    store_fixture,
)

pytestmark = pytest.mark.integration
be = store_fixture()


async def _role(be, user: str, org: str, app: str) -> str | None:
    got = await be.provider.get_knowledge_hub_context_permissions(user, org, app, parent_type="app")
    return got.get("role")


@pytest.mark.parametrize("app", [APP_U_A, APP_E_A])
async def test_a_user_of_the_linked_org_with_no_path_reads_the_app_with_no_capability(be, app: str) -> None:
    got = await be.provider.get_knowledge_hub_context_permissions(PRINC_A, OA, app, parent_type="app")
    assert got["role"] == "READER" and got["canEdit"] is False and got["canUpload"] is False


@pytest.mark.parametrize(("org", "app"), [(OB, APP_U_A), (OA, APP_U_B), (OA, APP_U_AB), (OB, APP_U_AB)])
async def test_no_role_for_an_app_of_another_org_or_of_several(be, org: str, app: str) -> None:
    assert await _role(be, PRINC_A, org, app) is None
