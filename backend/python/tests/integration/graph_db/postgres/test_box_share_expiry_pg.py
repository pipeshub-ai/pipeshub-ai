"""The Box end-date tests of ``graph_permissions/connectors/test_box_share_expiry_write_path.py`` on PostgreSQL: the
real processor writes, the real access check reads, and Box is the behaviour tests' fake API. pytest collects the
imported tests here, where ``backend`` is this store's. Each test has an org of its own, removed after it.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import uuid
from typing import TYPE_CHECKING

import pytest

from ...graph_permissions import write_path_support
from ...graph_permissions.connectors import test_box_walk_write_path as walk
from ...graph_permissions.connectors.test_box_events_write_path import box  # noqa: F401  (on ``backend`` below)
from ...graph_permissions.connectors.test_box_share_expiry_write_path import (  # noqa: F401  (collected here)
    ends_clock,
    test_a_dated_share_ends_at_the_first_sync_after_its_date,
    test_a_file_share_ends_and_its_folder_share_still_reaches_it,
    test_a_group_share_box_still_lists_after_its_date_grants_nothing,
    test_a_live_group_share_keeps_the_folder,
    test_box_unreadable_at_the_date_takes_only_the_share_that_passed,
    test_shared_with_me_left_by_a_refused_sign_in_grants_nothing,
)
from ...graph_permissions.connectors.test_box_walk_write_path import (  # noqa: F401  (the autouse fixture)
    no_full_sync_retry_owed,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable
    from contextlib import AbstractContextManager

pytestmark = pytest.mark.integration


class _PgBackend:
    name = "postgres"

    def __init__(self, provider: object) -> None:
        self.provider = provider


@pytest.fixture
async def backend(
    pg_provider: object, pg_db: object, org_ctx: Callable[[str], AbstractContextManager], monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[_PgBackend]:
    """This store, for the Neo4j and ArangoDB tests' ``box`` (the fake Box API mounted, a Box app seeded). The write-path
    helpers seed and read one org (``ORG``); here it is this test's own, bound for the test as this folder's tests bind
    theirs, and its rows are removed after it."""
    org = uuid.uuid4().hex[:24]
    monkeypatch.setattr(write_path_support, "ORG", org)
    monkeypatch.setattr(walk, "ORG", org)
    with org_ctx(org):
        yield _PgBackend(pg_provider)
    with org_ctx(org):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)
