"""The stamps of an interruption are on the claim store's clock at shutdown and at the start-up sweep, never the pod's.

A pod whose clock is 300 s off the store's stamps ``lastSyncFinishedAtTimestamp`` when it cuts a sync short (shutdown) or sweeps the
rows a crash left (boot); a peer's marker is compared with that stamp, so it is read from the store while the store is open."""
# ruff: noqa: ANN202
from __future__ import annotations

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import PgResumeClaimStore, ResumeClaim
from tests.support.resume_fake_pg import FakePg
from tests.unit.test_connectors_main import _make_container

LOG = logging.getLogger("store_clock")
SKEW = 300.0


@pytest.fixture(autouse=True)
def _no_active_store():
    rc.set_active_store(None)
    rc.reset_pod_clock_state()
    yield
    rc.set_active_store(None)
    rc.reset_pod_clock_state()


async def _open_skewed_store(pg: FakePg) -> PgResumeClaimStore:
    pg.skew = SKEW
    store = PgResumeClaimStore(LOG, pg.client(0), 3)
    store.boot_ms = await store.open_check()
    rc.set_active_store(store)
    return store


def _off_by_s(pg: FakePg) -> float:
    return abs(rc.coordination_now_ms() - pg.now_ms()) / 1000


async def test_the_syncs_are_cut_short_while_the_claim_store_is_still_open() -> None:
    """The interruption's finish time is stamped in the sync's finalizer, which runs inside ``coordinator.cancel_all``: the claim
    (and its store, and with it the store's clock) closes after it."""
    from app.connectors_main import shutdown_container_resources

    pg = FakePg(0.0)
    store = await _open_skewed_store(pg)
    seen: dict[str, float] = {}

    async def cancel_all() -> None:
        seen["off_by"] = _off_by_s(pg)

    container = _make_container()
    container.kafka_consumers = []
    container.messaging_producer = None
    container.resume_claim = ResumeClaim(LOG, store)
    with (
        patch("app.connectors_main.get_coordinator", return_value=MagicMock(cancel_all=cancel_all, stop=AsyncMock())),
        patch("app.connectors_main.stop_kafka_consumers", new_callable=AsyncMock),
        patch("app.connectors_main.stop_messaging_producer", new_callable=AsyncMock),
        patch("app.connectors_main.startup_service.shutdown", new_callable=AsyncMock),
    ):
        await shutdown_container_resources(container)
    assert seen["off_by"] < 5, f"the sync was cancelled {seen['off_by']:.0f} s off the store's clock: the store was closed first"
    assert store.closed


async def _sweep(pg: FakePg, open_after: float, monkeypatch: pytest.MonkeyPatch, *, wait: float = 0.2):
    from app.connectors_main import _sweep_stale_state

    monkeypatch.setattr("app.connectors_main.SWEEP_STORE_WAIT_SECONDS", wait)
    stamps: list[float] = []

    async def open_claim_store(app_container, logger):
        await asyncio.sleep(open_after)
        return await _open_skewed_store(pg)

    async def reset(graph_provider, logger) -> None:
        stamps.append(_off_by_s(pg))

    container = _make_container()
    container.resume_store_task = None
    with (
        patch("app.connectors_main._open_claim_store", open_claim_store),
        patch("app.connectors_main.reset_stale_sync_state", reset),
        patch("app.connectors_main.resume_without_claim", lambda: False),
    ):
        await _sweep_stale_state(container, MagicMock(), LOG)
        before_open = list(stamps)
        sweep = container.resume_sweep_task
        if isinstance(sweep, asyncio.Task):
            await asyncio.wait_for(sweep, 5)
        return container, before_open, stamps


async def test_the_boot_sweep_stamps_on_the_store_clock_when_the_store_opens_in_time(monkeypatch) -> None:
    pg = FakePg(0.0)
    _, _, stamps = await _sweep(pg, 0.01, monkeypatch)
    assert stamps and stamps[0] < 5, f"the sweep ran {stamps} s off the store's clock"


async def test_the_boot_sweep_waits_for_a_store_that_is_slow_to_open_and_never_stamps_from_the_pod_clock(monkeypatch) -> None:
    pg = FakePg(0.0)
    container, before_open, stamps = await _sweep(pg, 0.6, monkeypatch)
    assert before_open == [], "the sweep ran before the store opened: it would stamp from the pod's clock"
    assert isinstance(container.resume_sweep_task, asyncio.Task)
    assert stamps and stamps[0] < 5, f"the deferred sweep ran {stamps} s off the store's clock"


async def test_the_boot_sweep_is_not_deferred_when_no_claim_store_is_in_use(monkeypatch) -> None:
    """One process, or the operator's override: there is no store clock, and the pod's own is the only one."""
    from app.connectors_main import _sweep_stale_state

    ran: list[int] = []

    async def reset(graph_provider, logger) -> None:
        ran.append(1)

    container = _make_container()
    container.resume_store_task = None
    with patch("app.connectors_main.reset_stale_sync_state", reset), patch("app.connectors_main.resume_without_claim", lambda: True):
        await _sweep_stale_state(container, MagicMock(), LOG)
    assert ran == [1]


async def test_the_stale_sync_repair_does_not_stamp_before_the_store_clock_is_known() -> None:
    """The repair writes the interruption's finish time, which a peer's marker is compared with. While the store is opening or down the
    pod's clock (300 s ahead here) is the only one: nothing is written then, and the next pass after the store answers does."""
    from app.connectors_main import repair_stale_syncs

    rc.expect_store()
    with patch("app.connectors_main.for_each_org", new_callable=AsyncMock) as each_org:
        await repair_stale_syncs(MagicMock(), LOG)
        assert not each_org.await_count, "the repair ran on the pod's clock while the claim store was not open"
        rc.store_decided()
        await repair_stale_syncs(MagicMock(), LOG)
        assert each_org.await_count == 1


async def test_a_start_this_process_stamped_before_the_store_clock_was_known_is_marked_and_read_as_unknown() -> None:
    pg = FakePg(0.0)
    rc.expect_store()
    stamp = rc.run_start_stamp("c1")  # the store is not open: the pod's clock
    assert rc.start_clock_fields("c1", stamp) == {"syncStartClock": "pod", "syncStartedAtStore": None, "syncStartedAtStoreFor": None, "syncHeartbeatClock": "pod", "syncHeartbeatSeen": None, "syncHeartbeatSeenAt": None}
    store = await _open_skewed_store(pg)
    rc.store_decided()
    from app.connectors_main import _row_view
    assert rc.start_clock_fields("c1", stamp + 1) == {"syncStartClock": "store", "syncStartedAtStore": None, "syncStartedAtStoreFor": None, "syncHeartbeatClock": "store", "syncHeartbeatSeen": None, "syncHeartbeatSeenAt": None}, "another write is another stamp"
    view = _row_view({"status": "IDLE", "lastSyncStartedAtTimestamp": stamp, "syncStartClock": "pod"})
    assert view.start_unknown and view.last_started_ms == stamp
    corrected = _row_view({"status": "IDLE", "lastSyncStartedAtTimestamp": stamp, "syncStartClock": "store", "syncStartedAtStore": stamp + 300_000, "syncStartedAtStoreFor": stamp})
    assert not corrected.start_unknown and corrected.last_started_ms == stamp + 300_000
    legacy = _row_view({"status": "IDLE", "lastSyncStartedAtTimestamp": stamp})
    assert not legacy.start_unknown and legacy.last_started_ms == stamp
    assert store.closed is False


async def test_the_start_clock_is_corrected_next_to_the_original_and_the_original_is_left_alone() -> None:
    from app.connectors_main import _Built, _correct_pod_clock_starts

    pg = FakePg(0.0)
    rc.expect_store()
    stamp = rc.run_start_stamp("c1")
    store = await _open_skewed_store(pg)
    rc.store_decided()
    gp = MagicMock(update_node_fields_if_match=AsyncMock(return_value=True))
    await _correct_pod_clock_starts([_Built("o", "c1", "s3", {}, MagicMock(), gp)], store, LOG)
    updates, expected = gp.update_node_fields_if_match.await_args.args[2:4]
    assert "lastSyncStartedAtTimestamp" not in updates, "the heartbeat is keyed on it"
    assert updates == {"syncStartedAtStore": stamp + store.clock_offset_ms, "syncStartedAtStoreFor": stamp, "syncStartClock": "store"}
    assert expected == {"lastSyncStartedAtTimestamp": stamp, "syncStartClock": "pod"}
    assert rc.uncorrected_pod_clock_start("c1") is None


async def test_a_correction_that_does_not_apply_leaves_the_start_unknown() -> None:
    from app.connectors_main import _Built, _correct_pod_clock_starts

    pg = FakePg(0.0)
    rc.expect_store()
    rc.run_start_stamp("c1")
    store = await _open_skewed_store(pg)
    rc.store_decided()
    for gp in (MagicMock(update_node_fields_if_match=AsyncMock(return_value=False)),
               MagicMock(update_node_fields_if_match=AsyncMock(side_effect=RuntimeError("graph down")))):
        await _correct_pod_clock_starts([_Built("o", "c1", "s3", {}, MagicMock(), gp)], store, LOG)
        assert rc.uncorrected_pod_clock_start("c1") is not None
