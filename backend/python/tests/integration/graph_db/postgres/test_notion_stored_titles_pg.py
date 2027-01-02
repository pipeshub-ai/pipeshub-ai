"""The PostgreSQL twin of ../test_notion_stored_titles_real_backends.py. Needs a migrated database (PG_CORE_URL)."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.test_notion_stored_titles_real_backends import (
    a_stub_named_after_a_private_page_is_hidden,
)

from .test_authenticator_link_pg import world  # noqa: F401  (the fixture)
from .test_identity import w  # noqa: F401  (the fixture)

if TYPE_CHECKING:
    from tests.integration.graph_db.authenticator_link_support import LinkWorld

pytestmark = pytest.mark.integration


async def test_a_stub_named_after_a_private_page_is_hidden(world: LinkWorld) -> None:  # noqa: F811
    await a_stub_named_after_a_private_page_is_hidden(world)
