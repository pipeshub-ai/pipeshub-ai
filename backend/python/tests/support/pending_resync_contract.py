"""The conditional writes that decide who owns ``pendingResync``, on a real graph store: the values compared (a flag that is absent or false,
a start time, a stop mark) must match what the store gives back."""
from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Any

from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.resume_claim import owe_catch_up_on_live_run

if TYPE_CHECKING:
    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

APPS = "apps"
LOG = logging.getLogger("pending_resync_contract")


async def check_pending_resync_ownership(graph: IGraphDBProvider, key: str, app_doc: dict[str, Any]) -> None:
    async def row() -> dict[str, Any]:
        doc = await graph.get_document(key, APPS, raise_on_error=True)
        assert doc is not None
        return doc

    async def start(at: int, on: dict[str, Any]) -> bool:
        return await sr.write_app_status(graph, LOG, key, "SYNCING", run_started=True, serves_request_on=on, raise_on_error=True, at_ms=at)

    first = int(time.time() * 1000) - 60_000
    # A row that has never run and has no pendingFullSync at all: the absent fields compare equal.
    assert await graph.create_node_if_absent(key, APPS, {**app_doc, "status": "IDLE", "pendingResync": True})
    read = await row()
    assert await start(first, read) is True
    started = await row()
    assert started["status"] == "SYNCING" and started["lastSyncStartedAtTimestamp"] == first and started["pendingResync"] is False

    # A peer's catch-up on that run; a repeat of the start that landed is refused, so it does not clear it.
    assert await owe_catch_up_on_live_run(graph, key, started) is True
    assert await start(first, read) is False
    assert (await row())["pendingResync"] is True

    # A stop clears it and marks the run in one write; a peer that read the row before the stop is refused, one that reads it after owes nothing.
    before_stop = await row()
    await sr.record_stop(graph, key)
    stopped = await row()
    assert stopped["pendingResync"] is False and sr.stop_was_requested(stopped)
    assert await owe_catch_up_on_live_run(graph, key, before_stop) is False
    assert await owe_catch_up_on_live_run(graph, key, stopped) is True
    assert (await row())["pendingResync"] is False

    # An unanswered start's request goes back with IDLE, but not after a stop of that start.
    assert await sr._store_idle(graph, key, {"status": "IDLE"}, first) is True
    ended = await row()
    assert ended["status"] == "IDLE" and ended["pendingResync"] is False
    assert await graph.update_node(key, APPS, {"pendingResync": True, "pendingFullSync": False})
    assert await start(first + 1, await row()) is True, "the mark of the earlier run does not refuse the next start"
    assert await sr._store_idle(graph, key, {"status": "IDLE"}, first + 1) is True
    given_back = await row()
    assert given_back["status"] == "IDLE" and given_back["pendingResync"] is True

    # A full sync asked for after the row was read: the start is refused and nothing is cleared.
    assert await graph.update_node(key, APPS, {"pendingFullSync": True})
    assert await start(first + 2, given_back) is False
    kept = await row()
    assert kept["pendingResync"] is True and kept["pendingFullSync"] is True and kept["lastSyncStartedAtTimestamp"] == first + 1
