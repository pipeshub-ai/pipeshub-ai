"""``settle_shares_outside_window`` on PostgreSQL: the edges it reads and drops are the ones a share is made of."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.connectors.core.sync import shares_outside_window as mod
from app.connectors.core.sync.full_sync_coverage import FullSyncCoverage, FullSyncSeen

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = pytest.mark.integration

R, G = "records", "recordGroups"


@pytest.fixture
async def org(pg_provider, pg_db, org_ctx) -> AsyncIterator[str]:
    o = uuid.uuid4().hex[:24]
    yield o
    with org_ctx(o):
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.edges WHERE org_id = $1", o), write=True)
        await pg_db.run(lambda tx: tx.execute("DELETE FROM graph.nodes WHERE org_id = $1", o), write=True)


class _Slack:
    async def current_shared_groups(self, ids: list[str]) -> dict[str, list[str]]:
        return {"F1": ["C-GEN", "C-SALES"]}   # un-shared from #finance at the source


def _share(record: str, group: str) -> list[tuple[str, dict]]:
    return [
        ("inheritPermissions", {"from_id": record, "from_collection": R, "to_id": group, "to_collection": G}),
        ("belongsTo", {"from_id": record, "from_collection": R, "to_id": group, "to_collection": G}),
        ("nodeRelations", {"from_id": group, "from_collection": G, "to_id": record, "to_collection": R,
                           "relationshipType": "PARENT_CHILD"}),
    ]


async def test_an_unconfirmed_share_loses_its_three_edges_and_the_rest_stay(
    pg_provider, org, org_ctx, monkeypatch: pytest.MonkeyPatch,
) -> None:
    p = pg_provider
    monkeypatch.setattr(mod, "plan_missed", AsyncMock(return_value=([], [f"{R}/f1"], 0)))
    monkeypatch.setattr(mod, "note_structure_change", AsyncMock(return_value=True))
    with org_ctx(org):
        await p.batch_upsert_nodes([
            {"_key": "f1", "recordGroupId": "general", "externalRecordId": "F1"},
            {"_key": "f3", "recordGroupId": "general", "externalRecordId": "F3"},
        ], R)
        await p.batch_upsert_nodes([
            {"_key": "general", "externalGroupId": "C-GEN"}, {"_key": "sales", "externalGroupId": "C-SALES"},
            {"_key": "finance", "externalGroupId": "C-FIN"},
        ], G)
        edges = [*_share("f1", "general"), *_share("f1", "sales"), *_share("f1", "finance"), *_share("f3", "finance")]
        for collection in ("inheritPermissions", "belongsTo", "nodeRelations"):
            await p.batch_create_edges([e for c, e in edges if c == collection], collection)

        assert await mod.settle_shares_outside_window(
            _Slack(), "c1", p, FullSyncSeen(), FullSyncCoverage(window_start_ms=1), logging.getLogger("test"),
        ) is True

        async def held(record: str, group: str) -> list[bool]:
            return [
                await p.get_edge(record, R, group, G, "inheritPermissions") is not None,
                await p.get_edge(record, R, group, G, "belongsTo") is not None,
                await p.get_edge(group, G, record, R, "nodeRelations") is not None,
            ]

        assert await held("f1", "finance") == [False, False, False]
        assert await held("f1", "sales") == [True, True, True]
        assert await held("f1", "general") == [True, True, True]
        assert await held("f3", "finance") == [True, True, True], "a record the sync read is not touched"
