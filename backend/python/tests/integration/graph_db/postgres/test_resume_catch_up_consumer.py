"""A boot resume's licensed start meets a run that is alive in ANOTHER process, through the real consumer handler
(``EventService._handle_start_sync``), the real PostgreSQL graph provider, a real Redis claim store and OSS's real
``LocalSyncCoordinator``, one per process as in production. Faked: the broker (a delivery is a call of the handler), the connector's
initialisation and the spawn (counted).

Process A runs the connector (it holds A's local lease; the row is SYNCING with a heartbeat on the store's clock). A licence reaches
process B, whose coordinator knows nothing of A's lease and admits the event. The row is what tells B the run is alive: the licence
is not begun (the run's token is not written, no second run is spawned), the catch-up is recorded on the row (``pendingResync``) for
the run's own finish to hand back, and the event is acked. A run the publisher judged dead (a lapsed lease, however recent its last
heartbeat) is begun over, and only that exact run.
"""
# ruff: noqa: ANN202, F811
from __future__ import annotations

import logging
import os
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator
from app.connectors.services.event_service import EventService
from app.services.messaging.config import RedisConfig
from tests.integration.graph_db.postgres.conftest import *  # noqa: F403
from tests.integration.graph_db.postgres.test_conditional_writes import _app_doc, org  # noqa: F401
from tests.support.require_service import missing_when_required

pytestmark = pytest.mark.integration
LOG = logging.getLogger("resume_catch_up_consumer")


async def _redis_store(monkeypatch):
    url = os.environ.get("REDIS_RUNTIME_TEST_URL", "")
    if not url:
        missing_when_required("REDIS_RUNTIME_TEST_URL is not set (a disposable Redis for the claim store)")
    monkeypatch.delenv("REDIS_MODE", raising=False)
    monkeypatch.setenv("MESSAGE_BROKER", "redis")
    host, _, port = url.rpartition(":")
    try:
        store = await rc.ResumeClaimStore.open(LOG, RedisConfig(host=host, port=int(port)))
    except Exception as exc:
        missing_when_required(f"Redis at {url} does not answer: {exc}")
    if store is None:
        missing_when_required(f"Redis at {url} could not be opened")
    rc.set_active_store(store)
    return store


async def _deliver(pg_provider, org, store, *, consumer, row_fields, over_run=None):
    """A licence for a connector whose row is ``row_fields``, delivered to the consumer of process B (or of A, the control)."""
    coord_a = LocalSyncCoordinator(LOG)
    coord_b = coord_a if consumer == "same_process" else LocalSyncCoordinator(LOG)
    spawned = []

    async def spawn(lease, coro):
        coro.close()
        spawned.append(1)
        return MagicMock(name="task")

    cid = f"oc-{uuid.uuid4().hex[:8]}"
    now = int(time.time() * 1000)
    fields = {"status": "SYNCING", "lastSyncStartedAtTimestamp": now - 120_000, "updatedAtTimestamp": now - 20_000,
              rc.START_CLOCK: "store", rc.HB_CLOCK: "store", **row_fields(now)}
    assert await pg_provider.create_node_if_absent(cid, "apps", {**_app_doc(cid), "orgId": org, **fields})
    stored = await pg_provider.get_document(cid, "apps")
    admission_a, lease_a = await coord_a.begin(cid, org_id=org, message_ts_ms=now - 120_000)  # A's run holds A's lease
    token = uuid.uuid4().hex
    assert (await store.claim(cid, token, rc.OWED_ALWAYS)).kind == "acquired"
    service_b = EventService(LOG, MagicMock(), pg_provider)
    payload = {"orgId": org, "connectorId": cid, "resumeLicence": token, "timestamp": now}
    if over_run is not None:
        payload["resumeOverRun"] = list(over_run(stored))
    with patch("app.connectors.services.event_service.get_coordinator", lambda: coord_b), \
         patch.object(coord_b, "spawn", AsyncMock(side_effect=spawn)), \
         patch.object(service_b, "_ensure_connector", AsyncMock(return_value=MagicMock())):
        result = await service_b._handle_start_sync("s3", payload)
    row = await pg_provider.get_document(cid, "apps")
    out = {"result": result, "spawned": len(spawned), "token_on_row": row.get(rc.BOOT_RESUME_TOKEN) == token,
           "start_rewritten": row.get("lastSyncStartedAtTimestamp") != stored["lastSyncStartedAtTimestamp"],
           "owed": bool(row.get("pendingResync")), "status": row.get("status")}
    if lease_a is not None:
        await coord_a.end(lease_a)
    return out


@pytest.mark.parametrize("consumer", ["other_process", "same_process"])
async def test_a_licence_consumed_by_another_process_is_not_begun_on_a_live_run(pg_provider, org, org_ctx, monkeypatch, consumer) -> None:
    store = await _redis_store(monkeypatch)
    try:
        with org_ctx(org):
            out = await _deliver(pg_provider, org, store, consumer=consumer, row_fields=lambda now: {})
    finally:
        rc.set_active_store(None)
        await store.close()
    assert not out["token_on_row"] and not out["start_rewritten"] and out["spawned"] == 0, f"a licence began on a live run: {out}"
    assert out["status"] == "SYNCING"
    if consumer == "other_process":
        # B admitted the event (it cannot see A's lease): the row refused it, and carries the catch-up for A's run to hand back.
        assert out["owed"] and out["result"] is True, out
    # (in A's own process the coordinator holds the event as before: the same row, the same run, nothing spawned)


async def test_a_licence_over_the_run_its_publisher_judged_dead_is_begun_and_over_no_other(pg_provider, org, org_ctx, monkeypatch) -> None:
    """The publisher saw the run's lease lapse although its last heartbeat is recent (its pod was killed): the licence begins over exactly
    that run (its start and its heartbeat), and a run that has moved since (a heartbeat after the verdict) is alive and is left alone."""
    store = await _redis_store(monkeypatch)
    try:
        with org_ctx(org):
            dead = await _deliver(pg_provider, org, store, consumer="other_process", row_fields=lambda now: {},
                                  over_run=lambda row: (row["lastSyncStartedAtTimestamp"], row["updatedAtTimestamp"]))
            moved = await _deliver(pg_provider, org, store, consumer="other_process", row_fields=lambda now: {},
                                   over_run=lambda row: (row["lastSyncStartedAtTimestamp"], row["updatedAtTimestamp"] - 1))
    finally:
        rc.set_active_store(None)
        await store.close()
    assert dead["token_on_row"] and dead["spawned"] == 1 and dead["start_rewritten"], dead
    assert not moved["token_on_row"] and moved["spawned"] == 0 and moved["owed"], moved


async def test_a_licence_is_begun_on_a_run_whose_heartbeat_is_a_whole_stale_window_old(pg_provider, org, org_ctx, monkeypatch) -> None:
    store = await _redis_store(monkeypatch)
    try:
        with org_ctx(org):
            out = await _deliver(pg_provider, org, store, consumer="other_process",
                                 row_fields=lambda now: {"updatedAtTimestamp": now - 3 * 3600 * 1000})
    finally:
        rc.set_active_store(None)
        await store.close()
    assert out["token_on_row"] and out["spawned"] == 1, out
