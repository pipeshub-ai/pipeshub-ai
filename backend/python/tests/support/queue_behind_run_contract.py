"""``queue_behind_run`` on a real graph store: its compare-and-sets are decided by the values the store gives back (a start time, a heartbeat,
a stop mark that is absent or null) and must let exactly the right writer in: a live run is never written over by QUEUED, a dead run and an
idle row are queued, and a row that moves between the read and the write refuses the queue write."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from app.connectors.core.sync.resume_claim import QueueResult, queue_behind_run
from app.connectors.core.sync.sync_runner import SYNC_STOP_REQUESTED_FOR

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

APPS = "apps"
LOG = logging.getLogger("queue_behind_run_contract")
RACERS = 8


class _MovesAfterTheRead:
    """The provider, with the row changed right after the first read: the world moving between a read and the write that follows it."""

    def __init__(self, graph: IGraphDBProvider, key: str, change: dict[str, Any]) -> None:
        self._graph, self._key, self._change = graph, key, change

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self._graph, name)

    async def get_document(self, *args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        doc = await self._graph.get_document(*args, **kwargs)
        if self._change:
            change, self._change = self._change, {}
            assert await self._graph.update_node(self._key, APPS, change)
        return doc


async def check_queue_behind_run(graph: IGraphDBProvider, key: str, app_doc: dict[str, Any]) -> None:
    # A peer replica may exist, so a running row is judged by its heartbeat alone, whatever coordinator an earlier test left registered
    # (a sole process's local lease would prove the row a ghost: ``sole_process_holds_no_run``).
    with patch.dict(os.environ, {"PIPESHUB_APP_MAX_REPLICAS": "2"}):
        await _check(graph, key, app_doc)


async def _check(graph: IGraphDBProvider, key: str, app_doc: dict[str, Any]) -> None:
    async def row(k: str = key) -> dict[str, Any]:
        doc = await graph.get_document(k, APPS, raise_on_error=True)
        assert doc is not None
        return doc

    async def queue(provider: Any = graph, k: str = key, **kw: Any) -> QueueResult:  # noqa: ANN401
        return await queue_behind_run(provider, k, logger=LOG, **kw)

    now = int(time.time() * 1000)
    started = now - 600_000

    # racers on a live run: the run keeps its row and its status, whatever the order; the request is on it, never a QUEUED
    live = f"{key}-live"
    assert await graph.create_node_if_absent(live, APPS, {**app_doc, "status": "SYNCING", "lastSyncStartedAtTimestamp": started, "updatedAtTimestamp": now - 15_000})
    results = await asyncio.gather(*(queue(k=live) for _ in range(RACERS)))
    assert set(results) == {QueueResult.OWED}, results
    stored = await row(live)
    assert stored["status"] == "SYNCING" and stored["pendingResync"] is True
    assert stored["lastSyncStartedAtTimestamp"] == started and stored["updatedAtTimestamp"] == now - 15_000
    assert not stored.get("queuedAtTimestamp")

    # a run a person asked to stop: nothing is written (the stored stop mark equals the start)
    stopped = f"{key}-stopped"
    assert await graph.create_node_if_absent(stopped, APPS, {**app_doc, "status": "SYNCING", "lastSyncStartedAtTimestamp": started, "updatedAtTimestamp": now - 15_000, SYNC_STOP_REQUESTED_FOR: started})
    assert await queue(k=stopped) is QueueResult.STOPPED
    assert "pendingResync" not in await row(stopped) or (await row(stopped))["pendingResync"] in (None, False)

    # a dead run (a heartbeat a whole stale window old) is queued, once, with the heartbeat as read; a dead full sync as a full sync
    dead = f"{key}-dead"
    assert await graph.create_node_if_absent(dead, APPS, {**app_doc, "status": "FULL_SYNCING", "isLocked": True, "lastSyncStartedAtTimestamp": started, "updatedAtTimestamp": now - 4 * 3600 * 1000})
    results = await asyncio.gather(*(queue(k=dead) for _ in range(RACERS)))
    assert results.count(QueueResult.QUEUED) >= 1 and set(results) <= {QueueResult.QUEUED, QueueResult.OWED}, results
    stored = await row(dead)
    assert stored["status"] == "QUEUED" and stored["pendingResync"] is True and stored["pendingFullSync"] is True and stored["isLocked"] is False

    # a heartbeat that lands between the read and the write of a dead row refuses the queue write: the run is owed the request instead
    moving = f"{key}-moving"
    assert await graph.create_node_if_absent(moving, APPS, {**app_doc, "status": "SYNCING", "lastSyncStartedAtTimestamp": started, "updatedAtTimestamp": now - 4 * 3600 * 1000})
    assert await queue(_MovesAfterTheRead(graph, moving, {"updatedAtTimestamp": now}), k=moving) is QueueResult.OWED
    stored = await row(moving)
    assert stored["status"] == "SYNCING" and stored["pendingResync"] is True and stored["updatedAtTimestamp"] == now

    # a stop that lands between the read and the write of a dead row refuses the queue write
    stopping = f"{key}-stopping"
    assert await graph.create_node_if_absent(stopping, APPS, {**app_doc, "status": "SYNCING", "lastSyncStartedAtTimestamp": started, "updatedAtTimestamp": now - 4 * 3600 * 1000})
    assert await queue(_MovesAfterTheRead(graph, stopping, {SYNC_STOP_REQUESTED_FOR: started}), k=stopping) is QueueResult.STOPPED
    assert (await row(stopping))["status"] == "SYNCING"

    # an idle row is queued (the absent stop mark and start compare equal), as a full sync when asked
    idle = f"{key}-idle"
    assert await graph.create_node_if_absent(idle, APPS, {**app_doc, "status": "IDLE"})
    assert await queue(k=idle, full_sync=True) is QueueResult.QUEUED
    stored = await row(idle)
    assert stored["status"] == "QUEUED" and stored["pendingResync"] is True and stored["pendingFullSync"] is True and isinstance(stored["queuedAtTimestamp"], int)

    # a start that lands between the read and the write of an idle row refuses the queue write
    racing = f"{key}-racing"
    assert await graph.create_node_if_absent(racing, APPS, {**app_doc, "status": "IDLE"})
    began = {"status": "SYNCING", "lastSyncStartedAtTimestamp": now, "updatedAtTimestamp": now}
    assert await queue(_MovesAfterTheRead(graph, racing, began), k=racing) is QueueResult.OWED
    stored = await row(racing)
    assert stored["status"] == "SYNCING" and stored["lastSyncStartedAtTimestamp"] == now and stored["pendingResync"] is True
