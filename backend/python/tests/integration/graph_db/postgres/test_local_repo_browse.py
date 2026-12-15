"""The local repository browse migration on PostgreSQL against a real database: the same world and assertions as the Neo4j and ArangoDB suite
(``../test_local_repo_browse_real_backends.py``). Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none."""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.local_repo_browse_support import (
    assert_migration,
    purge,
    seed,
)

from .test_access import w as w

if TYPE_CHECKING:
    from .test_access import World

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("synced_first", [False, True], ids=["as-written-by-the-old-sync", "after-a-new-sync"])
@pytest.mark.parametrize("page_size", [None, 1], ids=["page-from-the-store-budget", "page-of-one"])
async def test_the_migration_hides_the_repository_group_and_lists_the_top_files_once(w: World, page_size: int | None, synced_first: bool) -> None:
    await seed(w.p, w.org)
    try:
        await assert_migration(w.p, w.org, logging.getLogger("local-repo-browse-pg"), page_size=page_size, synced_first=synced_first)
    finally:
        await purge(w.p)
