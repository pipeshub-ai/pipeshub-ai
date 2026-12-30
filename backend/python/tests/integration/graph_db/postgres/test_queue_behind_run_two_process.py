"""A start refused at the concurrency limit does not overwrite a run another process is running, on the real PostgreSQL graph provider.

Process A runs a connector: its row is SYNCING and its heartbeat (the run's own ``sync_runner._touch_while_running``) is a compare-and-set on
the row's status and start. Process B is at its limit (``CONNECTOR_SYNC_MAX_CONCURRENT=1`` with one other sync running) and knows nothing of A's
local lease; a schedule event for the connector reaches it through the real handler (``EventService._handle_start_sync``) and is answered
AT_CAPACITY. Written over the row as QUEUED, the request made A's next heartbeat fail and stopped A's run, and when B's slot freed the drain
started a second run beside it. Now the row keeps A's run and carries the request for it (``pendingResync``); A's heartbeat lands; the drain,
run for real after B's other sync ends, finds nothing to start.

Faked: the broker (a delivery is a call of the handler), the connector's initialisation, the dispatcher (it records what the drain publishes).
Needs a migrated database: PG_CORE_URL, PG_POOLER=none.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync import sync_runner as sr
from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator
from app.connectors.core.sync.sync_dispatcher import SubmitResult
from app.connectors.services.event_service import EventService
from app.core.org_context import OrgContext, bind
from tests.integration.graph_db.postgres.conftest import *  # noqa: F403

pytestmark = pytest.mark.integration
LOG = logging.getLogger("queue_behind_run_two_process")


@pytest.fixture
async def world(pg_provider, org_ctx, monkeypatch):  # noqa: ANN201
    """One org with a connector whose run process A holds; B's environment: a limit of one and a peer replica."""
    monkeypatch.setenv("CONNECTOR_SYNC_MAX_CONCURRENT", "1")
    monkeypatch.setenv("PIPESHUB_APP_MAX_REPLICAS", "2")
    org, cid = uuid.uuid4().hex[:24], f"qb-{uuid.uuid4().hex[:8]}"
    now = int(time.time() * 1000)
    started = now - 120_000
    with org_ctx(org):
        await pg_provider.batch_upsert_nodes([{"_key": org, "name": "org", "isActive": True}], "organizations")
        await pg_provider.batch_upsert_nodes([{
            "_key": cid, "id": cid, "type": "JIRA", "isActive": True, "orgId": org, "status": "SYNCING",
            "lastSyncStartedAtTimestamp": started, "updatedAtTimestamp": now - 20_000, rc.START_CLOCK: "store", rc.HB_CLOCK: "store",
        }], "apps")
        await pg_provider.batch_create_edges(
            [{"from_collection": "organizations", "from_id": org, "to_collection": "apps", "to_id": cid}], "orgAppRelation")
    yield org, cid, started
    with bind(OrgContext(org, None, "job", "job:test", "t")):
        for table in ("graph.edges", "graph.nodes"):
            await pg_provider._db.run(lambda tx, t=table: tx.execute(f"DELETE FROM {t} WHERE org_id = $1", org), write=True)


async def _a_heartbeat(pg_provider, cid: str, started: int) -> bool:
    """One beat of A's run: its own ``_touch_while_running``. True when A was superseded (the beat was refused, the run stops)."""
    lost: list[bool] = []
    done = asyncio.Event()
    with patch.object(sr, "SYNC_HEARTBEAT_SECONDS", 0.05):
        task = asyncio.create_task(sr._touch_while_running(pg_provider, cid, started, "SYNCING", done, lambda: lost.append(True), LOG))
        await asyncio.sleep(0.5)
        done.set()
        await task
    return bool(lost)


async def _b_drain(pg_provider) -> list[str]:
    published: list[str] = []

    async def submit(spec) -> SubmitResult:
        published.append(spec.connector_id)
        return SubmitResult.ACCEPTED

    dispatcher = MagicMock()
    dispatcher.submit = AsyncMock(side_effect=submit)
    coordinator = MagicMock(spec=["try_claim_once"])
    coordinator.try_claim_once = AsyncMock(return_value=True)
    with patch("app.connectors.core.sync.sync_dispatcher.get_dispatcher", return_value=dispatcher), \
            patch("app.connectors.core.sync.sync_coordinator.get_coordinator", return_value=coordinator):
        await asyncio.get_running_loop().create_task(sr.drain_queued_syncs(pg_provider, LOG), context=contextvars.Context())
    return published


async def test_a_start_refused_at_capacity_in_b_leaves_a_run_alive_and_the_drain_starts_nothing(pg_provider, org_ctx, world) -> None:
    org, cid, started = world
    coord_b = LocalSyncCoordinator(LOG)
    _admission, other = await coord_b.begin(f"other-{uuid.uuid4().hex[:6]}", org_id=org)   # B's one slot is taken by another sync
    assert other is not None
    service_b = EventService(LOG, MagicMock(), pg_provider)
    try:
        with patch("app.connectors.services.event_service.get_coordinator", lambda: coord_b), \
                patch.object(service_b, "_ensure_connector", AsyncMock(return_value=MagicMock())), \
                org_ctx(org):
            assert await service_b._handle_start_sync("jira", {"orgId": org, "connectorId": cid, "timestamp": int(time.time() * 1000)}) is True
            before = await pg_provider.get_document(cid, "apps")
            # A's next heartbeat (the run's own, one real beat) lands: A is not superseded
            superseded = await _a_heartbeat(pg_provider, cid, started)
            after_beat = await pg_provider.get_document(cid, "apps")

        assert superseded is False, f"A's heartbeat was refused, so its run stops: the row is {before['status']}"
        # the row still shows A's run, and carries the request for it
        assert before["status"] == "SYNCING", f"B queued the connector over A's live run: {before}"
        assert before["lastSyncStartedAtTimestamp"] == started and before["pendingResync"] is True
        assert after_beat["status"] == "SYNCING" and after_beat["updatedAtTimestamp"] > before["updatedAtTimestamp"]

        # B's other sync ends and the drain runs: nothing is queued for it to start beside A's run
        await coord_b.end(other)
        published = await _b_drain(pg_provider)
        assert cid not in published, f"the drain started a second run beside A's: {published}"
        with org_ctx(org):
            final = await pg_provider.get_document(cid, "apps")
        assert final["status"] == "SYNCING" and final["lastSyncStartedAtTimestamp"] == started
    finally:
        await coord_b.end(other)
