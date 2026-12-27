"""``legacy_page_reindex_contract`` and ``drive_reindex_after_sync_contract`` on PostgreSQL, with the provider class the services build; the Neo4j and ArangoDB
twin is ``test_reindex_after_sync_real_backends.py``. Needs a migrated database: PG_CORE_URL,
PG_POOLER=none."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.drive_reindex_after_sync_contract import (
    DRIVE_SCENARIOS,
)
from tests.integration.graph_db.dropbox_reindex_after_sync_contract import (
    DROPBOX_SCENARIOS,
)
from tests.integration.graph_db.legacy_page_reindex_contract import SCENARIOS

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("scenario", SCENARIOS + DRIVE_SCENARIOS + DROPBOX_SCENARIOS, ids=lambda s: s.__name__)
async def test_reindex_after_sync(pg_service_provider, scenario: Callable) -> None:
    await scenario(pg_service_provider)
