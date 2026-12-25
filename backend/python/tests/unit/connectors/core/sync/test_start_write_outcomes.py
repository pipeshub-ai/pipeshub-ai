"""The start write and a request landing around it: a request asked for after the decision read is kept, and a committed start whose replies are
all lost does not lose the request the run was serving."""
# ruff: noqa: ANN201, ANN202, ANN204
from __future__ import annotations

import contextlib
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.sync_dispatcher import SubmitResult, SyncSpec

LOG = logging.getLogger("start_write_outcomes")
CID = "c1"


class G:
    def __init__(self, row, on_upsert=None, lose_reply=0) -> None:
        self.row, self.on_upsert, self.lose_reply, self.upserts = dict(row), on_upsert, lose_reply, 0

    async def get_document(self, document_key=None, collection=None, raise_on_error=False, **_k):
        return dict(self.row)

    async def batch_upsert_nodes(self, nodes, collection=None, **_k):
        self.upserts += 1
        if self.on_upsert and self.upserts == 1:
            self.on_upsert(self.row)
        for n in nodes:
            self.row.update({k: v for k, v in n.items() if k != "id"})
        if self.upserts <= self.lose_reply:
            raise ConnectionError("reply lost after commit")
        return True

    async def update_node(self, key, collection, fields=None, **_k):
        self.row.update(fields)
        return True

    async def update_node_fields_if_match(self, key, collection, fields, expected, **_k):
        if all(self.row.get(k) == v for k, v in expected.items()):
            self.row.update(fields)
            return True
        return False

    def __getattr__(self, name):
        return AsyncMock(return_value=None)


async def _run(g):
    submitted = []

    class D:
        async def submit(self, spec):
            submitted.append(spec)
            return SubmitResult.ACCEPTED

    connector = MagicMock()
    connector.run_sync = AsyncMock()
    with patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", lambda: D()), \
         patch.object(sr, "drain_queued_syncs", AsyncMock(return_value=[])):
        with contextlib.suppress(BaseException):
            await sr.run_sync_task(connector, CID, g, LOG, resync_spec=SyncSpec(connector_id=CID, connector_name="s3", org_id="o"))
        await sr.join_cleanup_tasks(5)
    return submitted


def _base():
    return {"id": CID, "status": "IDLE", "lastSyncStartedAtTimestamp": 1, "updatedAtTimestamp": 1, "pendingResync": True, "pendingFullSync": False}


@pytest.mark.parametrize("landing", ["full_sync_request", "filter_save_only", "nothing"])
@pytest.mark.asyncio
async def test_a_request_landing_between_the_decision_read_and_the_start_write(landing) -> None:
    def inject(row):
        if landing == "full_sync_request":
            row.update(pendingFullSync=True, pendingResync=True)
        elif landing == "filter_save_only":
            row.update(pendingFullSync=True)

    g = G(_base(), on_upsert=inject)
    submitted = await _run(g)
    print(f"FULLSYNC landing={landing} submitted={len(submitted)} pendingResync={g.row.get('pendingResync')} pendingFullSync={g.row.get('pendingFullSync')} status={g.row.get('status')}")
    if landing == "full_sync_request":
        assert len(submitted) == 1 and g.row.get("pendingFullSync") is True, "the full-sync request asked after the decision read is re-issued once (and runs full)"
    if landing == "nothing":
        assert len(submitted) == 0, "the earlier request was served by this run"


@pytest.mark.asyncio
async def test_a_committed_start_whose_replies_are_all_lost(monkeypatch) -> None:
    g = G(_base(), lose_reply=10)
    submitted = await _run(g)
    print(f"LOSTREPLY submitted={len(submitted)} pendingResync={g.row.get('pendingResync')} status={g.row.get('status')} upserts={g.upserts}")
    assert g.row.get("pendingResync") is True or submitted, "the request this run was serving is lost: the run never started, the row is IDLE, the flag is gone"


@pytest.mark.asyncio
async def test_a_committed_start_whose_replies_are_all_lost_is_re_issued_by_the_finish_and_not_in_a_loop() -> None:
    """The request goes back on the row and the finalizer re-issues it (a connector with no schedule would otherwise keep it until its next boot or
    manual run); a second failed start of the same connector inside the window re-issues nothing (a store that refuses every write)."""
    getattr(sr, "_START_FAILED_REISSUED_AT", {}).clear()
    first = await _run(G(_base(), lose_reply=10))
    second = await _run(G(_base(), lose_reply=10))
    assert len(first) == 1 and second == []
