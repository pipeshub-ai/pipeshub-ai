"""The rules of the boot resume that are not a fleet scenario: the licence at the consumer, batching and lanes of the store,
health and metrics, the operator's override, shutdown, the stamp of a run's start."""
# ruff: noqa: ANN201, ANN202
from __future__ import annotations

import asyncio
import gc
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import (
    PgResumeClaimStore,
    ResumeClaim,
    StoreUnavailable,
)
from app.connectors.core.sync.sync_coordinator import SyncLease
from app.connectors.core.sync.sync_runner import stop_was_requested
from app.connectors.services.event_service import EventService
from tests.support.platform_event_capture import captured_events, facts
from tests.support.resume_fake_pg import FakePg
from tests.support.resume_world import World, run_virtual
from tests.unit.connectors.services.coordinator_stub import installed_stub

LOG = logging.getLogger("t")


async def _store(pg: FakePg, pod: int = 0, pool: int = 3) -> PgResumeClaimStore:
    store = PgResumeClaimStore(LOG, pg.client(pod), pool)
    store.boot_ms = await store.open_check()
    return store


# --- the licence at the consumer -----------------------------------------------------------------------------------------------


@pytest.fixture
def service():
    graph = AsyncMock()
    graph.get_document = AsyncMock(return_value=None)
    container = MagicMock()
    return EventService(MagicMock(spec=logging.Logger), container, graph)


@pytest.mark.parametrize("verdict,acked", [(False, True), (None, False)])
async def test_an_event_whose_licence_is_gone_is_dropped_and_one_nobody_can_check_is_redelivered(service, verdict, acked) -> None:
    with installed_stub() as stub, patch("app.connectors.services.event_service.redeem_licence", AsyncMock(return_value=verdict)), \
            patch.object(service, "_start_sync_with_lease", AsyncMock(return_value=(True, False))) as started:
        result = await service._handle_start_sync("s3", {"orgId": "o", "connectorId": "c1", "resumeLicence": "tok"})
    assert result is acked
    started.assert_not_called()
    assert stub.acquired == stub.released == ["c1"], "the admission is given back, nothing runs"


async def test_an_event_without_a_licence_is_not_checked_and_not_fenced(service) -> None:
    redeem, fence = AsyncMock(return_value=False), AsyncMock(return_value=False)
    service.graph_provider.get_document = AsyncMock(return_value={"_key": "c1", "orgId": "o", "status": "IDLE"})
    with installed_stub() as stub, patch("app.connectors.services.event_service.redeem_licence", redeem), \
            patch("app.connectors.services.event_service.begin_licence", fence), \
            patch.object(service, "_ensure_connector", AsyncMock(return_value=MagicMock())):
        assert await service._handle_start_sync("s3", {"orgId": "o", "connectorId": "c1"}) is True
    redeem.assert_not_called()
    fence.assert_not_called()
    assert stub.spawn.await_count == 1


async def test_a_finished_runs_follow_up_is_fenced_by_the_row_with_no_licence_to_redeem(service) -> None:
    """``rowFence``: a run alive on the row, which this process's coordinator cannot see, keeps the request; nothing is spawned beside it."""
    now = rc.coordination_now_ms()
    live = {"_key": "c1", "orgId": "o", "status": "SYNCING", "lastSyncStartedAtTimestamp": now - 60_000, "updatedAtTimestamp": now - 5_000}
    for doc, spawned in ((live, 0), ({"_key": "c1", "orgId": "o", "status": "IDLE"}, 1)):
        service.graph_provider.get_document = AsyncMock(return_value=doc)
        service.graph_provider.update_node_fields_if_match = AsyncMock(return_value=True)
        redeem = AsyncMock()
        with installed_stub() as stub, patch("app.connectors.services.event_service.redeem_licence", redeem), \
                patch.object(service, "_ensure_connector", AsyncMock(return_value=MagicMock())):
            stub.spawn.side_effect = lambda lease, coro: (coro.close(), setattr(lease, "task", MagicMock()))[1]
            assert await service._handle_start_sync("s3", {"orgId": "o", "connectorId": "c1", "rowFence": "tok"}) is True
        redeem.assert_not_called()
        assert stub.spawn.await_count == spawned
        [write] = service.graph_provider.update_node_fields_if_match.await_args_list[:1]
        assert ("pendingResync" in write.args[2]) is (spawned == 0) and (write.args[2].get("bootResumeToken") == "tok") is (spawned == 1)


@pytest.mark.parametrize("event", [{"rowFence": "tok"}, {"rowFence": "tok", "fullSync": True}, {"fullSync": True}])
async def test_a_stop_answered_before_the_first_running_write_is_marked_on_the_row(service, event) -> None:
    """The stop came after the handler's last look at the lease and found no run to mark; a peer's catch-up in the prep would start it again."""
    row = {"_key": "c1", "orgId": "o", "status": "IDLE", "lastSyncStartedAtTimestamp": 1000}
    leases, before_spawn = [], []

    def running(updates) -> bool:
        if updates.get("status") in ("SYNCING", "FULL_SYNCING"):
            leases[0].stop_requested.set()
        row.update({k: v for k, v in updates.items() if k != "id"})
        return True

    service.graph_provider.get_document = AsyncMock(side_effect=lambda *_a, **_k: dict(row))
    service.graph_provider.update_node_fields_if_match = AsyncMock(side_effect=lambda _i, _c, updates, _e: running(updates))
    service.graph_provider.batch_upsert_nodes = AsyncMock(side_effect=lambda nodes, _c: running(nodes[0]))
    service.graph_provider.delete_sync_points_by_connector_id = AsyncMock(return_value=(0, True))
    start = service._start_sync_with_lease

    async def holding(*args, **kwargs) -> tuple[bool, bool]:
        leases.extend(a for a in [*args, *kwargs.values()] if isinstance(a, SyncLease))
        return await start(*args, **kwargs)

    with installed_stub() as stub, patch.object(service, "_ensure_connector", AsyncMock(return_value=MagicMock())), \
            patch.object(service, "_start_sync_with_lease", holding):
        stub.spawn.side_effect = lambda lease, coro: before_spawn.append(dict(row)) or (coro.close(), setattr(lease, "task", MagicMock()))[1]
        assert await service._handle_start_sync("s3", {"orgId": "o", "connectorId": "c1", **event}) is True
    [seen] = before_spawn
    assert seen["status"] in ("SYNCING", "FULL_SYNCING") and stop_was_requested(seen)


async def _licensed(service, doc, payload_extra=None, *, update=None):
    calls: list[str] = []
    service.graph_provider.get_document = AsyncMock(return_value=doc)
    service.graph_provider.update_node_fields_if_match = update or AsyncMock(side_effect=lambda *a, **k: calls.append("fence") or True)

    async def delete_points(**k):
        calls.append("prep")
        return 0, True

    service.graph_provider.delete_sync_points_by_connector_id = delete_points
    with installed_stub() as stub, patch("app.connectors.services.event_service.redeem_licence", AsyncMock(return_value=True)), \
            patch.object(service, "_ensure_connector", AsyncMock(return_value=MagicMock())), \
            patch.object(service, "_update_app_status", AsyncMock()), patch.object(service, "_release_full_sync_lock", AsyncMock()), \
            patch.object(service, "_kh_scope_begin", AsyncMock(return_value=0), create=True), \
            patch.object(service, "_kh_scope_end", AsyncMock(), create=True):
        stub.spawn.side_effect = lambda lease, coro: calls.append("spawn") or (coro.close(), setattr(lease, "task", MagicMock()))[1]
        result = await service._handle_start_sync("s3", {"orgId": "o", "connectorId": "c1", "resumeLicence": "tok", **(payload_extra or {})})
    return result, calls


async def test_the_first_delivery_of_a_licence_fences_the_row_before_the_prep_and_the_spawn(service) -> None:
    result, calls = await _licensed(service, {"_key": "c1", "orgId": "o", "status": "IDLE"}, {"fullSync": True})
    assert result is True
    assert calls[:1] == ["fence"] and calls.index("fence") < calls.index("prep") < calls.index("spawn"), calls
    args = service.graph_provider.update_node_fields_if_match.await_args.args
    assert args[3] == {"bootResumeToken": None, "status": "IDLE", "lastSyncStartedAtTimestamp": None, "updatedAtTimestamp": None}, "compare-and-set on the row as it was read"
    assert args[2]["bootResumeToken"] == "tok" and args[2]["status"] == "FULL_SYNCING" and args[2]["lastSyncStartedAtTimestamp"] > 0


async def test_a_second_delivery_of_the_same_licence_is_dropped_by_the_row(service) -> None:
    result, calls = await _licensed(service, {"_key": "c1", "orgId": "o", "status": "SYNCING", "bootResumeToken": "tok"})
    assert result is True and calls == [], "a redelivery after a completed start starts nothing"


async def test_a_delivery_that_loses_the_race_for_the_row_is_dropped(service) -> None:
    doc = {"_key": "c1", "orgId": "o", "status": "IDLE"}

    async def lose(key, collection, updates, expected, *a, **k):
        doc["bootResumeToken"] = "the-winners"  # the other delivery's write landed between this one's read and its write
        return False

    result, calls = await _licensed(service, doc, update=AsyncMock(side_effect=lose))
    assert result is True and calls == [], "a zombie consumer and its successor race on one row: one wins"


async def test_a_licence_for_a_connector_whose_run_is_alive_begins_nothing_and_records_the_catch_up(service) -> None:
    """The coordinator of this process admitted the event (it cannot see another process's run); the row says the run is alive."""
    import time

    now = int(time.time() * 1000)
    doc = {"_key": "c1", "orgId": "o", "status": "SYNCING", "lastSyncStartedAtTimestamp": now - 600_000, "updatedAtTimestamp": now - 5_000, "syncHeartbeatClock": "store"}

    async def cas(key, collection, updates, expected, *a, **k):
        if any(doc.get(f) != v for f, v in expected.items()):
            return False
        doc.update(updates)
        return True

    result, calls = await _licensed(service, doc, update=AsyncMock(side_effect=cas))
    assert result is True, "acked: a redelivery would only find the same live run"
    assert calls == [], "no prep, no spawn"
    assert doc["pendingResync"] is True and "bootResumeToken" not in doc and doc["status"] == "SYNCING"


async def test_a_row_that_cannot_be_written_redelivers_the_event(service) -> None:
    result, calls = await _licensed(service, {"_key": "c1", "orgId": "o", "status": "IDLE"}, update=AsyncMock(side_effect=RuntimeError("graph down")))
    assert result is False and calls == []


async def test_a_process_with_no_store_cannot_check_a_licence() -> None:
    rc.set_active_store(None)
    assert await rc.redeem_licence("c", "t") is None


def test_the_dispatcher_carries_the_licence_in_the_event() -> None:
    from app.connectors.core.sync.sync_dispatcher import SyncEventDispatcher, SyncSpec

    producer = MagicMock()
    producer.send_message = AsyncMock()
    d = SyncEventDispatcher(LOG, producer)

    async def go() -> None:
        with patch("app.connectors.core.sync.sync_dispatcher.get_coordinator", return_value=None):
            await d.submit(SyncSpec("c", "s3", "o", resume_licence="tok"))
            await d.submit(SyncSpec("c", "s3", "o"))
            await d.submit(SyncSpec("c", "s3", "o", resume_licence="tok", resume_over_run=(1000, 2000)))
            await d.submit(SyncSpec("c", "s3", "o", resume_over_run=(1000, 2000)))

    asyncio.run(go())
    first, second, judged, unlicensed = (c.kwargs["message"]["payload"] for c in producer.send_message.await_args_list)
    assert first["resumeLicence"] == "tok" and "resumeLicence" not in second
    assert "resumeOverRun" not in first and "resumeOverRun" not in second
    assert judged["resumeOverRun"] == [1000, 2000], "the run the publisher judged dead travels with the licence"
    assert "resumeOverRun" not in unlicensed, "no licence, nothing to begin over"


def test_the_start_handler_reads_the_judged_run_from_the_event() -> None:
    from app.connectors.services.event_service import _over_run

    assert _over_run({"resumeOverRun": [1000, 2000]}) == (1000, 2000)
    for bad in (None, [1], [1, 2, 3], ["a", 2], [True, 2], "12", {"a": 1}):
        assert _over_run({"resumeOverRun": bad}) is None
    assert _over_run({}) is None


# --- the store ----------------------------------------------------------------------------------------------------------------


def test_concurrent_renews_are_one_batch_and_each_caller_gets_its_own_answer() -> None:
    async def go() -> None:
        pg = FakePg(0.05)
        store = await _store(pg)
        for i in range(30):
            await store.claim(f"c{i}", f"t{i}", 0)
        before = pg.statements
        out = await store.renew_many([(f"c{i}", f"t{i}") for i in range(30)] + [("c0", "stolen")])
        assert pg.statements - before == 3, "one renew statement, one touch, one clock read, whatever the number of holders"
        assert out["c1"] is True
        assert out["c0"] in (True, False)
        gone = await store.renew_many([("c1", "not-mine"), ("c2", "t2")])
        assert gone == {"c1": False, "c2": True}

    run_virtual(go)


def test_the_holders_of_a_process_renew_in_one_call_per_interval() -> None:
    async def go() -> None:
        pg = FakePg(0.05)
        store = await _store(pg)
        claim = ResumeClaim(LOG, store)
        calls = []
        real = store.renew_many

        async def counting(items):
            calls.append(len(items))
            return await real(items)

        store.renew_many = counting
        for i in range(25):
            res = await store.claim(f"c{i}", f"t{i}", 0)
            claim._register(f"c{i}", f"t{i}")
            assert res.kind == "acquired"
        await asyncio.sleep(130)
        assert calls and max(calls) == 25 and len(calls) <= 5, calls
        for h in list(claim._holders.values()):
            claim._unregister(h)
        await claim.close()

    run_virtual(go)


@pytest.mark.parametrize("pool", [1, 2, 3, 4])
def test_a_renew_is_not_queued_behind_claims_and_fences(pool) -> None:
    """With three connections or more one of them only renews: a renew costs its own round trips, never the wait for a free
    connection behind claims. With fewer, the renew goes first in a single lane."""
    async def go() -> float:
        pg = FakePg(1.0)
        store = await _store(pg, pool=pool)
        claims = [asyncio.create_task(store.claim(f"q{i}", f"t{i}", 0)) for i in range(40)]
        await asyncio.sleep(1)
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        await store.renew_many([("q0", "t0")])
        took = loop.time() - t0
        await asyncio.gather(*claims)
        return took

    took = run_virtual(go)
    # wall-clock-ok: the loop is virtual (tests.support.resume_world.VLoop); these are virtual seconds
    assert took < (7 if pool >= 3 else 20), f"the renew waited {took:.0f} s behind the queue of claims"


def test_calls_queued_when_the_store_gets_shut_fail_at_once_not_one_timeout_each() -> None:
    async def go() -> float:
        pg = FakePg(0.05)
        store = await _store(pg)
        pg.down, pg.blackhole = True, True
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        results = await asyncio.gather(*[store.claim(f"c{i}", f"t{i}", 0) for i in range(10)], return_exceptions=True)
        assert all(isinstance(r, StoreUnavailable) for r in results)
        return loop.time() - t0

    took = run_virtual(go)
    # wall-clock-ok: the loop is virtual (tests.support.resume_world.VLoop); these are virtual seconds
    assert took < 100, f"{took:.0f} s: the calls queued behind a shut store each ran out their own timeout"


def test_a_call_queued_when_the_store_is_shut_fails_at_once_and_uncounted() -> None:
    async def go() -> None:
        pg = FakePg(0.05)
        store = await _store(pg)
        pg.down = True
        for _ in range(3):
            with pytest.raises(StoreUnavailable):
                await store.claim("c", "t", 0)
        assert store.tripped
        pg.blackhole = True
        t0 = asyncio.get_running_loop().time()
        with pytest.raises(StoreUnavailable) as e:
            await store.claim("c2", "t2", 0)
        # wall-clock-ok: the loop is virtual (tests.support.resume_world.VLoop); these are virtual seconds
        assert e.value.shut and asyncio.get_running_loop().time() - t0 < 1
        await store.close()

    run_virtual(go)


def test_a_pg_probe_that_answers_opens_the_store_again() -> None:
    async def go() -> None:
        pg = FakePg(0.05)
        store = await _store(pg)
        pg.down = True
        for _ in range(3):
            with pytest.raises(StoreUnavailable):
                await store.claim("c", "t", 0)
        pg.down = False
        # wall-clock-ok: the loop is virtual (tests.support.resume_world.VLoop); these are virtual seconds
        await asyncio.wait_for(store.wait_open(), 30)
        assert not store.tripped
        assert (await store.claim("c", "t", 0)).kind == "acquired"
        await store.close()

    run_virtual(go)


# --- health, metrics, logs ----------------------------------------------------------------------------------------------------


def test_boot_resume_health_survives_the_consumers_clearing_their_registry() -> None:
    from app.connectors_main import _component_status, component_health

    rc.STATUS.reset()
    rc.STATUS.active, rc.STATUS.remaining = True, 7
    _component_status.clear()
    got = component_health()["boot_resume"]
    assert got["state"] == "resuming" and got["remaining"] == 7 and got["required"] is False
    rc.STATUS.store_shut_since = 1.0
    assert component_health()["boot_resume"]["state"] == "waiting_for_store"
    rc.STATUS.reset()
    assert "boot_resume" not in component_health()


def test_the_error_line_comes_after_a_minute_and_then_every_ten_minutes(caplog: pytest.LogCaptureFixture) -> None:
    from app.connectors_main import _boot_resume_monitor

    async def go() -> None:
        rc.STATUS.reset()
        rc.STATUS.active, rc.STATUS.remaining = True, 3
        rc.STATUS.store_shut_since = asyncio.get_running_loop().time()
        task = asyncio.create_task(_boot_resume_monitor(LOG))
        await asyncio.sleep(1300)
        task.cancel()

    with caplog.at_level(logging.ERROR):
        run_virtual(go)
    lines = [r for r in caplog.records if r.levelno == logging.ERROR and "boot_resume.waiting_for_store" in r.getMessage()]
    assert len(lines) == 3, [r.getMessage() for r in lines]
    rc.STATUS.reset()


def test_the_pending_gauge_and_the_override_gauge_are_published() -> None:
    rc.STATUS.reset()
    rc.STATUS.active, rc.STATUS.remaining, rc.STATUS.unclaimed = True, 4, True
    rc.STATUS.store_shut_since = 1.0
    with captured_events("connector.boot_resume.measured") as events:
        async def go():
            rc.publish_status_metrics()

        run_virtual(go)
    (measured,) = facts(events, "connector.boot_resume.measured")
    assert measured["waiting_for_store"] == 4.0 and measured["resuming"] == 0.0
    assert measured["unclaimed"] is True
    assert measured["clock_skew_seconds"] == 0.0 and measured["clock_skewed"] is False
    rc.STATUS.reset()


# --- the operator's override, shutdown, the stamp -----------------------------------------------------------------------------


def test_the_override_resumes_every_connector_without_a_claim_and_says_so(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    monkeypatch.setenv("CONNECTOR_RESUME_WITHOUT_CLAIM", "1")
    ids = [f"c{i}" for i in range(20)]

    async def go():
        w = World(ids, pods=2, store_now_ms=lambda: 0)
        opened = []

        async def open_store(i):
            opened.append(i)
            raise AssertionError("the claim store must not be opened")

        w.open_store = open_store
        with w.patched():
            w.start()
            await w.settle(300)
            r = w.report()
            await w.close()
        return r, w, opened

    with caplog.at_level(logging.WARNING):
        r, w, opened = run_virtual(go)
    assert not opened and r["unstarted"] == 0
    assert all(w.published[c] == 2 for c in ids), "no claim: each of the two pods publishes a start for each connector"
    assert any("CONNECTOR_RESUME_WITHOUT_CLAIM" in r.getMessage() for r in caplog.records)
    assert rc.STATUS.unclaimed
    rc.STATUS.reset()


def test_shutdown_with_the_store_down_and_licences_held_ends_within_the_bound_and_a_peer_recovers_them() -> None:
    async def go():
        pg = FakePg(0.05)
        store = await _store(pg)
        claim = ResumeClaim(LOG, store)
        for i in range(32):
            await store.claim(f"c{i}", f"t{i}", 0)
            claim._register(f"c{i}", f"t{i}")
        pg.down, pg.blackhole = True, True
        t0 = asyncio.get_running_loop().time()
        await claim.close()
        took = asyncio.get_running_loop().time() - t0
        pg.down = False
        peer = await _store(pg, pod=1)
        await asyncio.sleep(300)  # the lease and the takeover grace
        kinds = {(await peer.claim(f"c{i}", "peer", 0)).kind for i in range(32)}
        return took, kinds

    took, kinds = run_virtual(go)
    # wall-clock-ok: the loop is virtual (tests.support.resume_world.VLoop); these are virtual seconds
    assert took < 30, took
    assert kinds == {"lapsed"}, "what shutdown could not give back is recovered by the takeover rule"


def test_a_finish_that_fails_after_shutdown_stopped_waiting_leaves_no_unread_error() -> None:
    async def go():
        unread: list[dict] = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, context: unread.append(context))
        pg = FakePg(0.05)
        store = await _store(pg)
        claim = ResumeClaim(LOG, store)
        await store.claim("c", "t", 0)
        claim._register("c", "t")
        pg.down, pg.blackhole = True, True
        failed = []
        with patch.object(store, "_fail", side_effect=lambda op, *a, _fail=store._fail: (failed.append(op), _fail(op, *a))[1]):
            await claim.close()
            assert failed == [], "the finish outlives the wait"
            await asyncio.sleep(300)  # past the store's own limit for a call
        gc.collect()
        return failed, unread

    failed, unread = run_virtual(go)
    assert failed, "the finish failed after the wait was over"
    assert unread == []


def test_a_runs_start_is_stamped_on_the_stores_clock() -> None:
    store = MagicMock()
    store.clock_offset_ms = 300_000
    with patch.object(rc._p(), "active", store):
        import time

        got = rc.coordination_now_ms()
    assert abs(got - (int(time.time() * 1000) + 300_000)) < 2000
    with patch.object(rc._p(), "active", None):
        assert abs(rc.coordination_now_ms() - int(time.time() * 1000)) < 2000
    import inspect

    from app.connectors.core.sync import sync_runner

    assert "run_started_at = run_start_stamp(connector_id)" in inspect.getsource(sync_runner.run_sync_task)


def test_a_redeem_of_the_current_licence_is_idempotent_and_a_superseded_one_is_dropped() -> None:
    async def go():
        pg = FakePg(0.05)
        store = await _store(pg)
        await store.claim("c", "old", 0)
        assert await store.redeem("c", "old") is True
        assert await store.redeem("c", "old") is True, "a redelivery of the current licence redeems again"
        assert await store.redeem("c", "never-issued") is False
        await asyncio.sleep(300)
        assert (await store.claim("c", "peer", 0)).kind == "lapsed"
        assert (await store.adopt("c", "old", "new", 0))[0] == "redeemed", "adopt is refused once the licence is spent"
        await store.claim("d", "t1", 0)
        await asyncio.sleep(300)
        assert (await store.claim("d", "peer", 0)).kind == "lapsed"
        assert (await store.adopt("d", "t1", "t2", 0))[0] == "adopted"
        assert await store.redeem("d", "t1") is False, "a superseded licence is dropped"
        assert await store.redeem("d", "t2") is True

    run_virtual(go)


async def test_the_stale_syncing_repair_fires_for_a_crash_between_the_first_status_write_and_the_spawn() -> None:
    """The one case left unstarted: the fence wrote SYNCING and the consumer died before the run was spawned. The row shows SYNCING
    with a heartbeat that never moves: the stale-sync repair marks it failed and owed (pendingResync), so the next boot resumes it."""
    from app.connectors.core.sync.sync_runner import (
        repair_stale_sync,
        stale_sync_after_ms,
        sync_progress_is_stale,
    )

    now = 10_000_000_000
    doc = {"id": "c1", "status": "SYNCING", "updatedAtTimestamp": now - stale_sync_after_ms() - 1, "lastSyncStartedAtTimestamp": now - 10_000_000, "bootResumeToken": "tok"}
    assert sync_progress_is_stale(doc, now)
    graph = MagicMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    assert await repair_stale_sync(graph, "c1", doc, now) is True
    updates = graph.update_node_fields_if_match.await_args.args[2]
    assert updates["status"] == "IDLE" and updates["pendingResync"] is True


async def test_two_deliveries_that_both_read_the_row_before_either_writes_start_exactly_one() -> None:
    """The fence is the row's own compare-and-set, not a read followed by a write."""
    row: dict = {"_key": "c1", "orgId": "o", "status": "IDLE"}
    both_read = asyncio.Barrier(2)
    reads = [0]

    class Graph:
        async def get_document(self, key, collection, raise_on_error=False):
            seen = dict(row)
            reads[0] += 1
            if reads[0] <= 2:
                await both_read.wait()  # the first two deliveries have both read before either writes
            return seen

        async def update_node_fields_if_match(self, key, collection, updates, expected, *a, **k):
            if any(row.get(f) != v for f, v in expected.items()):
                return False
            row.update(updates)
            return True

    graph = Graph()
    results = await asyncio.gather(rc.begin_licence(graph, "c1", "tok", "SYNCING"), rc.begin_licence(graph, "c1", "tok", "SYNCING"))
    assert sorted(results) == [False, True], results
    assert row["bootResumeToken"] == "tok" and row["status"] == "SYNCING"
    assert await rc.begin_licence(graph, "c1", "tok", "SYNCING") is False, "a delivery after the start finds the token"
    assert await rc.begin_licence(graph, "c1", "tok-of-the-next-boot", "SYNCING") == rc.LIVE_RUN, "the first start is alive: nothing is begun on it"
    row["status"] = "IDLE"  # its run ended
    assert await rc.begin_licence(graph, "c1", "tok-of-the-next-boot", "SYNCING") is True, "a later licence is a new start"


def test_a_finish_cancelled_by_the_shutdown_is_written_as_started_when_the_publish_had_returned() -> None:
    """``close`` cancels the finish in flight and writes what the holder's outcome was: the marker of a start, not a give-back."""
    from app.connectors.core.sync.resume_claim import ResumeJob, RowView, StartOutcome

    async def go():
        pg = FakePg(0.1)
        store = await _store(pg)
        claim = ResumeClaim(LOG, store)

        async def read_row():
            return RowView()

        async def publish(token):
            return StartOutcome.STARTED

        async def never(*a):
            raise AssertionError

        job = ResumeJob("c1", 0, read_row, publish, never)
        await claim.resume_one(job)  # claimed, published; its finish is now in flight (about 0.8 s)
        await asyncio.sleep(0.3)
        await claim.close()
        peer = await _store(pg, pod=1)
        return (await peer.claim("c1", "peer", 0)).kind, await peer.redeem("c1", "x")

    kind, _ = run_virtual(go)
    assert kind == "done", f"a peer finds {kind}: the licence was given back as not started after its publish had returned"


def test_a_redeemed_licence_is_never_given_back_as_not_started() -> None:
    """The store's own rule, whatever the caller asks: once a consumer has redeemed a licence its start is made or in flight."""
    async def go():
        pg = FakePg(0.05)
        store = await _store(pg)
        got = await store.claim("c1", "t1", 0)
        assert await store.redeem("c1", "t1") is True
        assert await store.finish("c1", "t1", started=False, stamp=got.stamp) is True
        assert (await store.claim("c1", "peer", 0)).kind == "done", "no marker was written for a start that is in flight"
        got2 = await store.claim("c2", "t2", 0)
        assert await store.finish("c2", "t2", started=False, stamp=got2.stamp) is True
        assert (await store.claim("c2", "peer", 0)).kind == "acquired", "an unredeemed licence is still given back"

    run_virtual(go)


async def test_a_start_that_fails_after_the_fence_releases_the_token_so_the_redelivery_retries(service) -> None:
    """The lock write raises after the row was fenced: the event is redelivered, and its licence (redeemed again) can begin the start."""
    row: dict = {"_key": "c1", "orgId": "o", "status": "IDLE"}

    async def get_document(*a, **k):
        return dict(row)

    async def cas(key, collection, updates, expected, *a, **k):
        if any(row.get(f) != v for f, v in expected.items()):
            return False
        row.update({f: v for f, v in updates.items() if v is not None})
        for f, v in updates.items():
            if v is None:
                row.pop(f, None)
        return True

    service.graph_provider.get_document = get_document
    service.graph_provider.update_node_fields_if_match = cas
    service.graph_provider.delete_sync_points_by_connector_id = AsyncMock(return_value=(0, True))
    payload = {"orgId": "o", "connectorId": "c1", "resumeLicence": "tok", "fullSync": True}
    with installed_stub() as stub, patch("app.connectors.services.event_service.redeem_licence", AsyncMock(return_value=True)), \
            patch.object(service, "_ensure_connector", AsyncMock(return_value=MagicMock())), \
            patch.object(service, "_release_full_sync_lock", AsyncMock()), \
            patch.object(service, "_update_app_status", AsyncMock(side_effect=[RuntimeError("lock write failed"), None, None])):
        first = await service._handle_start_sync("s3", payload)
        assert first is False and "bootResumeToken" not in row, "the failed start gives the token back"
        assert row["status"] == "IDLE", "and the running status the fence wrote: no run is behind it, and a live-looking row would refuse the redelivery"
        second = await service._handle_start_sync("s3", payload)
    assert second is True and row["bootResumeToken"] == "tok" and stub.spawn.await_count == 1, "the redelivery began the start"


def test_a_holder_that_lost_its_lease_before_the_publish_gives_the_licence_back_and_waits() -> None:
    from app.connectors.core.sync.resume_claim import ResumeJob, RowView

    async def go():
        pg = FakePg(0.05)
        store = await _store(pg)
        claim = ResumeClaim(LOG, store)
        published = []

        async def read_row():
            claim._holders["c1"].lost = True  # the renew found the lease gone while the row was being read
            return RowView()

        async def publish(token):
            published.append(token)

        async def never(*a):
            raise AssertionError

        job = ResumeJob("c1", 0, read_row, publish, never)
        wait = await claim.resume_one(job)
        await asyncio.sleep(5)
        return wait, published, (await store.claim("c1", "peer", 0)).kind

    wait, published, peer = run_virtual(go)
    assert wait is True and published == [], "a holder that lost its lease starts nothing and waits behind the new holder"
    assert peer == "acquired", "its licence was given back"


@pytest.mark.parametrize(
    ("status", "heartbeat_age_min", "expected"),
    [("SYNCING", 1, True), ("FULL_SYNCING", 5, True), ("SYNCING", 60, False), ("FULL_SYNCING", 600, False), ("QUEUED", 600, True), ("IDLE", 1, False)],
)
def test_a_row_left_syncing_by_a_pod_that_was_killed_is_resumed_not_read_as_a_run_in_flight(status, heartbeat_age_min, expected) -> None:
    """A run is alive while its heartbeat moves; a row whose heartbeat stopped for the stale window is a dead pod's, not a run."""
    from app.connectors.core.sync.resume_claim import RowView

    store = MagicMock()
    store.boot_ms = 0
    store.now_ms = lambda: 10_000_000_000
    claim = ResumeClaim(LOG, store)
    row = RowView(status=status, last_started_ms=1, updated_ms=10_000_000_000 - heartbeat_age_min * 60_000)
    assert claim._serves_the_resume(0, row) is expected


async def test_the_stale_repair_and_the_interruption_stamp_are_on_the_stores_clock() -> None:
    """Owed (the time a run was interrupted) is ordered against a resume marker: both must be the store's time, whichever pod wrote it."""
    import inspect
    import time

    from app.connectors.core.sync import sync_runner
    from app.connectors_main import _repair_stale

    store = MagicMock()
    store.clock_offset_ms = -300_000  # this pod's clock is 5 minutes ahead of the store's
    graph = MagicMock()
    graph.update_node_fields_if_match = AsyncMock(return_value=True)
    doc = {"id": "c1", "status": "SYNCING", "updatedAtTimestamp": 1, "lastSyncStartedAtTimestamp": 1}
    with patch.object(rc._p(), "active", store):
        assert await _repair_stale(graph, LOG, [doc]) == ["c1"]
    finished = graph.update_node_fields_if_match.await_args.args[2]["lastSyncFinishedAtTimestamp"]
    assert abs(finished - (int(time.time() * 1000) - 300_000)) < 5000, "the repair stamped the interruption with the pod's clock"
    assert "finished_at = coordination_now_ms()" in inspect.getsource(sync_runner._finalize)
