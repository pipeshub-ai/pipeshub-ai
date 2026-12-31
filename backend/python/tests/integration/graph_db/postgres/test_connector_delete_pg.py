"""A connector's delete on PostgreSQL, where every read of a connector needs one org.

Needs a migrated database: PG_CORE_URL (a `pipeshub_connectors_login` DSN), PG_POOLER=none."""
from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from tests.integration.graph_db.connector_delete_contract import CASES, DeletesOn

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]


@pytest.fixture
async def deletes(pg_provider, pg_db, org_ctx, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[DeletesOn]:
    started = DeletesOn(pg_provider, monkeypatch)
    try:
        yield await started.start()
    finally:
        for org in started.orgs:
            with org_ctx(org):
                await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", org), write=True)
                await pg_db.run(lambda tx, org=org: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", org), write=True)


@pytest.mark.parametrize("case", CASES)
async def test_a_connector_delete_on_postgresql(deletes: DeletesOn, case: str) -> None:
    await CASES[case](deletes)
