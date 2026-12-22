"""An unscoped keyword search never reads a project's hidden collection, on the PostgreSQL graph store.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""
from __future__ import annotations

import pytest

from tests.integration.graph_db.test_hidden_collection_grep_scope_real_backends import (
    check_hidden_collection_grep_scope,
)

pytestmark = pytest.mark.integration


async def test_an_unscoped_grep_never_reads_a_hidden_collection(pg_provider) -> None:
    await check_hidden_collection_grep_scope(pg_provider)
