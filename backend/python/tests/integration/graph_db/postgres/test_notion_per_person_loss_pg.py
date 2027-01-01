"""The PostgreSQL twin of ../test_notion_per_person_loss_real_backends.py. Needs a migrated database (PG_CORE_URL)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.test_notion_per_person_loss_real_backends import (
    each_person_keeps_only_what_their_own_account_shows,
)

from .test_authenticator_link_pg import world  # noqa: F401  (the fixture)
from .test_identity import w  # noqa: F401  (the fixture)

if TYPE_CHECKING:
    from tests.integration.graph_db.authenticator_link_support import LinkWorld

pytestmark = pytest.mark.integration


async def test_each_person_keeps_only_what_their_own_account_shows(world: LinkWorld, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    await each_person_keeps_only_what_their_own_account_shows(world, caplog)
