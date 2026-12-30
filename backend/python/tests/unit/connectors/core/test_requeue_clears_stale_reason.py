"""Putting a record back in line clears the reason it held: the Knowledge Hub list shows a queued record's reason, so a reason from an
earlier attempt (a failure, a wait that is over) would read as why it waits now. A later write that has a reason of its own sets it."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

from app.connectors.core.base.data_processor.data_source_entities_processor import (
    DataSourceEntitiesProcessor,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.modules.indexing.rate_limit_deferral import DeferralPlan, deferral_updates
from app.utils.user_errors import RETRY_SCHEDULED

OLD = "We couldn't read this file. It may be damaged or in a format we can't open."


def _processor(tx: AsyncMock) -> DataSourceEntitiesProcessor:
    store = MagicMock(spec=GraphDataStore)
    store.is_transient_error = MagicMock(return_value=False)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=tx)
    ctx.__aexit__ = AsyncMock(return_value=False)
    store.transaction = MagicMock(return_value=ctx)
    proc = DataSourceEntitiesProcessor(MagicMock(), store, AsyncMock())
    proc.org_id = "org-1"
    return proc


async def test_the_status_reset_clears_the_old_reason() -> None:
    stored = {"_key": "r1", "indexingStatus": "FAILED", "reason": OLD}
    tx = AsyncMock()
    tx.get_record_by_key = AsyncMock(return_value=stored)
    await _processor(tx)._reset_indexing_status_to_queued("r1", tx)
    [(rows, _), _] = tx.batch_update_nodes.await_args
    after = {**stored, **rows[0]}
    assert after["indexingStatus"] == "QUEUED" and after["reason"] is None


async def test_dropping_the_indexed_copy_clears_the_old_reason() -> None:
    stored = {"_key": "r1", "indexingStatus": "COMPLETED", "virtualRecordId": "v1", "lastIndexTimestamp": 1, "reason": OLD}
    tx = MagicMock()
    tx.get_record_by_key = AsyncMock(return_value=stored)
    proc = _processor(tx)
    graph = proc.data_store_provider.graph_provider = MagicMock()
    graph.get_nodes_by_field_in = AsyncMock(return_value=[stored])
    graph.update_nodes_fields_if_match = AsyncMock(return_value=["r1"])
    proc._access_changed = AsyncMock()
    proc._publish_membership_sync = AsyncMock()
    await proc.drop_indexed_copies([MagicMock(id="r1")], "c1")
    (_, [(_, dropped, _)]), _ = graph.update_nodes_fields_if_match.await_args
    after = {**stored, **dropped}
    assert after["indexingStatus"] == "NOT_STARTED" and after["reason"] is None


async def test_a_requeue_with_its_own_reason_after_the_reset_shows_that_reason() -> None:
    stored = {"_key": "r1", "indexingStatus": "FAILED", "reason": OLD}
    tx = AsyncMock()
    tx.get_record_by_key = AsyncMock(return_value=stored)
    await _processor(tx)._reset_indexing_status_to_queued("r1", tx)
    [(rows, _), _] = tx.batch_update_nodes.await_args
    after = {**stored, **rows[0]}
    after.update(deferral_updates(DeferralPlan(not_before_ms=2, since_ms=1, give_up=False), reason=RETRY_SCHEDULED, record=after, now_ms=1))
    assert after["indexingStatus"] == "QUEUED" and after["reason"] == RETRY_SCHEDULED
