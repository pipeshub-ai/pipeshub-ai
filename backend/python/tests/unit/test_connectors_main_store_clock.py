"""The stamps of an interruption are on the claim store's clock at shutdown and at the start-up sweep, never the pod's.

A pod whose clock is 300 s off the store's stamps ``lastSyncFinishedAtTimestamp`` when it cuts a sync short (shutdown) or sweeps the
rows a crash left (boot); a peer's marker is compared with that stamp, so it is read from the store while the store is open."""
# ruff: noqa: ANN201, ANN202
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
    yield
    rc.set_active_store(None)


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
