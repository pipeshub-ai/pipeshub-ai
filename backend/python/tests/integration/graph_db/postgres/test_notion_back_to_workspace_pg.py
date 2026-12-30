"""A Notion connector switched back to "Everyone in the workspace", on PostgreSQL: the twin of
../test_notion_back_to_workspace_real_backends.py.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none; without it the case skips.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db import (
    test_notion_back_to_workspace_real_backends as cases,
)

from .test_authenticator_link_pg import w, world  # noqa: F401  (fixtures)

if TYPE_CHECKING:
    from tests.integration.graph_db.authenticator_link_support import LinkWorld

pytestmark = pytest.mark.integration


async def test_a_page_only_one_person_could_open_never_reaches_the_workspace(world: LinkWorld) -> None:  # noqa: F811
    await cases.a_page_only_one_person_could_open_never_reaches_the_workspace(world)
