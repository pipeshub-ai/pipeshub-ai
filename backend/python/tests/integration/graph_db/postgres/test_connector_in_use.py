"""Which agents hold up the delete of a connector, on PostgreSQL (``../connector_in_use_support``). Neo4j and ArangoDB run the same
check in ``../test_connector_in_use_real_backends.py``.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.connector_in_use_support import check

if TYPE_CHECKING:
    from app.services.graph_db.postgres import PostgresGraphProvider

pytestmark = pytest.mark.integration


async def test_agents_whose_keeper_can_use_the_connector_hold_up_its_delete(pg_provider: PostgresGraphProvider) -> None:
    await check(pg_provider, without_owner_counts=True)
