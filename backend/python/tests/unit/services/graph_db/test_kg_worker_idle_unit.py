"""The projection worker at rest (no database, virtual loop time, one org): while every listener is up a notification wakes it, so an idle
worker looks about once a minute instead of every poll; with a listener down, or lost, it keeps the poll; work that is due by time still runs on time."""
from __future__ import annotations

import asyncio
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services.graph_db.postgres import connector_stats, record_status
from app.services.graph_db.postgres.kg import (
    bootstrap,
    catchup,
    counts,
    depth,
    gone,
    legacy,
    net,
    restamp,
)
from app.services.graph_db.postgres.kg import worker as worker_mod
from app.services.graph_db.postgres.kg.worker import RECHECK_S, KgWorker
from tests.support.loop_clock import virtual_loop_time

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

ORG = "o"
GONE_RUN = gone.run  # the real pass; the rig fakes it


class _NoUow:
    """The phases are faked; the one unit the worker runs itself is its probe notification, which ``deliver`` hands to the listeners (or not: a deaf one)."""

    def __init__(self) -> None:
        self.deliver: Callable[[], None] | None = None
        self.probes = 0

    def uow(self) -> object:
        class Unit:
            async def __aenter__(self) -> object:
                return object()

            async def __aexit__(self, *_a: object) -> None:
                return None
        return Unit()

    async def run(self, go: Callable[[object], Awaitable[None]], **_k: object) -> None:
        class Tx:
            notified = False

            async def execute(self, *_a: object) -> None:
                return None
        await go(Tx())
        self.probes += 1
        if self.deliver is not None:
            asyncio.get_running_loop().call_soon(self.deliver)


class _Listener:
    """Stands in for ``PgListener``: keeps the callbacks it was given, and says whether it is up."""

    def __init__(self, made: list[_Listener], dsn: str, channel: str, on_notify: Callable[[str], None], *,
                 on_reconnect: Callable[[], None] | None = None, on_lost: Callable[[], None] | None = None) -> None:
        self.channel, self.on_notify, self.on_reconnect, self.on_lost, self.up = channel, on_notify, on_reconnect, on_lost, True
        made.append(self)

    def start(self) -> None:
        return None

    def healthy(self) -> bool:
        return self.up

    async def stop(self) -> None:
        return None


class Rig:
    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.listeners: list[_Listener] = []
        self.org_lists = 0
        self.calls: dict[str, list[float]] = {"depth": [], "bootstrap": [], "verify": [], "restamp": [], "catchup": []}
        monkeypatch.setattr(worker_mod, "PgListener", lambda *a, **k: _Listener(self.listeners, *a, **k))
        loop = asyncio.get_running_loop()
        monkeypatch.setattr(time, "monotonic", lambda: loop.time())     # the due times follow the virtual clock, not a busy runner's

        async def nothing(*_a: object, **_k: object) -> int:
            return 0

        def recorder(name: str) -> Callable[..., object]:
            async def call(*_a: object, **_k: object) -> int:
                self.calls[name].append(loop.time())
                return 0
            return call
        for mod, name in ((net, "demote_pending"), (counts, "run"), (gone, "run"), (connector_stats, "run"), (record_status, "run"),
                          (legacy, "publish"), (worker_mod, "drain_or_retry")):
            monkeypatch.setattr(mod, name, nothing)
        monkeypatch.setattr(worker_mod, "lag", AsyncMock(return_value=0))
        monkeypatch.setattr(depth, "run_due", recorder("depth"))
        monkeypatch.setattr(bootstrap, "bring_to_enforce", recorder("bootstrap"))
        monkeypatch.setattr(net, "verify_due", recorder("verify"))
        monkeypatch.setattr(restamp, "run_jobs", recorder("restamp"))
        monkeypatch.setattr(catchup, "run", recorder("catchup"))
        monkeypatch.setattr(gone, "_fast", set())

        async def orgs() -> list[str]:
            self.org_lists += 1
            return [ORG]
        self.db = _NoUow()
        self.db.deliver = lambda: self.listeners[0].on_notify(self.worker.id)
        self.worker = KgWorker(self.db, orgs, dsn="postgresql://listen", poll_s=5.0)  # type: ignore[arg-type]
        self.t0 = loop.time()

    def since_start(self, name: str) -> list[float]:
        return [round(t - self.t0, 2) for t in self.calls[name]]


@pytest.fixture
async def rig(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    virtual_loop_time(monkeypatch)
    r = Rig(monkeypatch)
    yield r
    await r.worker.stop()


async def test_an_idle_worker_with_its_listeners_up_looks_about_once_a_minute(rig: Rig) -> None:
    rig.worker.start()
    await asyncio.sleep(60)
    assert rig.worker.passes <= 2, rig.worker.passes                     # was one pass every poll (5 s) plus the recheck: about 11
    assert rig.org_lists <= 14, rig.org_lists                            # was about 58: every pass of the loops listed the orgs (the probe names one org)
    for name in ("depth", "bootstrap", "verify", "restamp", "catchup"):
        assert len(rig.calls[name]) <= 2, (name, rig.since_start(name))


async def test_a_listener_that_is_up_but_delivers_nothing_is_not_trusted_and_the_poll_is_kept(rig: Rig) -> None:
    rig.db.deliver = None                                                # a LISTEN through a transaction pooler: up, and deaf
    rig.worker.start()
    await asyncio.sleep(60)
    assert rig.db.probes == 1                                            # asked once, not at every pass
    assert rig.worker.passes >= 10, rig.worker.passes
    for name in ("depth", "bootstrap", "verify"):
        assert len(rig.calls[name]) >= 10, (name, rig.since_start(name))
    rig.listeners[0].on_notify(rig.worker.id)                            # the probe arrives after all: the listeners deliver
    await asyncio.sleep(rig.worker._poll + RECHECK_S)                    # the poll it was in ends first
    resting = rig.worker.passes
    await asyncio.sleep(30)
    assert rig.worker.passes == resting


async def test_a_listener_that_connects_again_proves_it_delivers_again(rig: Rig) -> None:
    rig.worker.start()
    await asyncio.sleep(10)
    assert rig.db.probes == 1
    rig.db.deliver = None
    rig.listeners[0].on_reconnect()                                      # a new connection, which may not deliver
    await asyncio.sleep(30)
    assert rig.db.probes == 2 and rig.worker.passes >= 6                 # asked again, and polled while nothing came back


async def test_with_a_listener_down_the_worker_keeps_its_poll(rig: Rig) -> None:
    rig.worker.start()
    rig.listeners[0].up = False
    await asyncio.sleep(60)
    assert rig.worker.passes >= 10, rig.worker.passes
    assert len(rig.calls["depth"]) >= 10 and len(rig.calls["bootstrap"]) >= 10


async def test_a_lost_listener_ends_the_wait_and_the_poll_takes_over(rig: Rig) -> None:
    rig.worker.start()
    assert len(rig.listeners) == 3 and all(ln.on_lost is not None for ln in rig.listeners), "every listener says when its connection is lost"
    await asyncio.sleep(10)                                              # in the long wait now
    before = rig.worker.passes
    rig.listeners[1].up = False
    rig.listeners[1].on_lost()
    await asyncio.sleep(RECHECK_S)
    assert rig.worker.passes == before + 1                               # the lost connection ended the wait at once
    await asyncio.sleep(30)
    assert rig.worker.passes >= before + 1 + 5                           # and while it is down the worker polls


async def test_a_notification_starts_a_pass_within_the_recheck(rig: Rig) -> None:
    rig.worker.start()
    await asyncio.sleep(10)
    before = rig.worker.passes
    rig.listeners[0].on_notify("")
    await asyncio.sleep(RECHECK_S)
    assert rig.worker.passes == before + 1


async def test_a_restamp_job_announced_to_a_resting_worker_is_taken_at_once(rig: Rig) -> None:
    rig.worker.start()
    await asyncio.sleep(20)
    seen = len(rig.calls["restamp"])
    rig.listeners[1].on_notify("")                                       # what the job hides stays hidden until it is done
    await asyncio.sleep(0.01)
    assert len(rig.calls["restamp"]) == seen + 1, rig.since_start("restamp")


async def test_a_notification_wakes_the_bootstrap_and_depth_loops_within_the_poll(rig: Rig) -> None:
    rig.worker.start()
    await asyncio.sleep(20)
    seen = {name: len(rig.calls[name]) for name in ("depth", "bootstrap")}
    rig.listeners[0].on_notify("")                                       # a new connector, say: its turn and depth must not wait for the safety net
    await asyncio.sleep(rig.worker._poll + 0.01)
    for name in ("depth", "bootstrap"):
        assert len(rig.calls[name]) == seen[name] + 1, (name, rig.since_start(name))


async def test_a_sweep_left_after_a_purge_runs_again_within_the_recheck(rig: Rig) -> None:
    gone._fast.add(ORG)                                                  # its pages may drop nothing and the pass then reports no work
    rig.worker.start()
    await asyncio.sleep(2 * RECHECK_S + 0.01)
    assert rig.worker.passes >= 2
    gone._fast.clear()
    await asyncio.sleep(rig.worker._poll + 2 * RECHECK_S)               # the one poll before the probe came back and the listeners were trusted
    resting = rig.worker.passes
    await asyncio.sleep(30)
    assert rig.worker.passes == resting


async def test_work_due_at_20_s_runs_by_21_s_without_the_loops_polling_before(rig: Rig) -> None:
    now = time.monotonic()
    rig.worker._depth_state.since[(ORG, "app-1")] = now - depth.QUIET_S + 20                 # not ready since 10 s ago: recomputed 20 s from now
    rig.worker._due[(ORG, "app-2")] = now + 20                                               # a bootstrap retry 20 s from now
    rig.worker._verify_states[(ORG, "app-3")] = net.VerifyState(due=now + 20)                # a verify due 20 s from now
    rig.worker.start()
    await asyncio.sleep(21)
    for name in ("depth", "bootstrap", "verify"):
        at = rig.since_start(name)
        assert at[0] == 0 and len(at) == 2 and 19.5 <= at[1] <= 21, (name, at)


async def test_the_org_list_is_read_once_per_poll_for_all_the_loops(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    monkeypatch.setattr("app.services.pg_runtime.listen_dsn", lambda *a: None)
    monkeypatch.setattr(KgWorker, "start", lambda self: None)
    clock = [1000.0]
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock[0])
    provider = MagicMock(spec=PostgresGraphProvider)
    provider._db = object()
    provider.get_all_orgs = AsyncMock(return_value=[{"_key": ORG}])
    w = worker_mod.start_for(provider, MagicMock())
    assert w is not None
    assert [await w._orgs() for _ in range(4)] == [[ORG]] * 4
    assert provider.get_all_orgs.await_count == 1
    clock[0] += w._poll                                                  # a new org is served within the poll, as before
    assert await w._orgs() == [ORG] and provider.get_all_orgs.await_count == 2


async def test_a_retry_that_falls_due_while_the_pass_runs_is_taken_within_the_poll(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    loop = asyncio.get_running_loop()

    async def slow_pass(*_a: object, **_k: object) -> int:
        rig.calls["bootstrap"].append(loop.time())
        await asyncio.sleep(1)                                           # the retry below falls due half-way through
        return 0
    monkeypatch.setattr(bootstrap, "bring_to_enforce", slow_pass)
    rig.worker._due[(ORG, "app-1")] = time.monotonic() + 0.5
    rig.worker.start()
    await asyncio.sleep(10)
    at = rig.since_start("bootstrap")
    assert len(at) >= 2 and at[1] <= rig.worker._poll + 1.5, at        # was the safety net: the passed deadline was not counted


def test_next_turn_in_counts_a_deadline_passed_since_the_pass_began_and_not_one_the_pass_saw() -> None:
    due = {(ORG, "fell-due"): 105.0, (ORG, "seen"): 99.0, (ORG, "later"): 130.0, (ORG, "running"): bootstrap._NEVER}
    assert bootstrap.next_turn_in(due, 110.0, since=100.0) == 0.0      # passed during the pass: its turn is now
    assert bootstrap.next_turn_in({(ORG, "seen"): 99.0, (ORG, "later"): 130.0}, 110.0, since=100.0) == 20.0
    assert bootstrap.next_turn_in({}, 110.0, since=100.0) == bootstrap._NEVER


async def test_only_this_workers_own_probe_proves_the_listeners_deliver(rig: Rig) -> None:
    rig.db.deliver = None                                                # the probe never comes back
    rig.worker.start()
    await asyncio.sleep(10)
    rig.listeners[0].on_notify("kg-other-worker")                       # another process's notification on a listener the probe has not reached
    rig.listeners[2].on_notify("org/app")                                # and a demotion request
    await asyncio.sleep(RECHECK_S)
    polled = rig.worker.passes
    await asyncio.sleep(30)
    assert rig.worker.passes >= polled + 5, rig.worker.passes           # still the poll: neither proves this worker's writes reach the listener


async def test_a_probe_that_could_not_be_sent_is_sent_again(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[str] = []

    async def orgs() -> list[str]:
        return list(served)
    rig.worker._orgs = orgs                                              # no org yet: nothing to send the probe through
    rig.worker.start()
    await asyncio.sleep(10)
    assert rig.db.probes == 0
    served.append(ORG)
    await asyncio.sleep(10)
    assert rig.db.probes == 1
    resting = rig.worker.passes
    await asyncio.sleep(30)
    assert rig.worker.passes <= resting + 1, rig.worker.passes


async def test_a_sweep_flag_left_by_an_org_no_longer_served_does_not_keep_the_worker_busy(rig: Rig) -> None:
    gone._fast.add("org-removed")                                        # it was sweeping when it went: no pass visits it again
    rig.worker.start()
    await asyncio.sleep(60)
    assert rig.worker.passes <= 3, rig.worker.passes                    # was a pass every recheck (about 200)
    assert "org-removed" not in gone._fast


async def test_a_writers_notification_has_the_org_list_read_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    monkeypatch.setattr("app.services.pg_runtime.listen_dsn", lambda *a: None)
    monkeypatch.setattr(KgWorker, "start", lambda self: None)
    clock = [1000.0]
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: clock[0])
    provider = MagicMock(spec=PostgresGraphProvider)
    provider._db = object()
    provider.get_all_orgs = AsyncMock(return_value=[{"_key": ORG}])
    w = worker_mod.start_for(provider, MagicMock())
    assert w is not None
    assert await w._orgs() == [ORG]
    provider.get_all_orgs.return_value = [{"_key": ORG}, {"_key": "new"}]        # an org created just after the list was read
    w._on_notify(w.id)                                                   # the worker's own probe changes nothing
    assert await w._orgs() == [ORG]
    w._on_notify("")                                                     # the new org's first write
    assert await w._orgs() == [ORG, "new"] and provider.get_all_orgs.await_count == 2


async def test_a_notification_during_the_org_listing_has_the_next_call_read_again(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    monkeypatch.setattr("app.services.pg_runtime.listen_dsn", lambda *a: None)
    monkeypatch.setattr(KgWorker, "start", lambda self: None)
    monkeypatch.setattr(worker_mod.time, "monotonic", lambda: 1000.0)
    provider = MagicMock(spec=PostgresGraphProvider)
    provider._db = object()
    w: KgWorker | None = None

    async def listing(**_k: object) -> list[dict]:
        assert w is not None
        if provider.get_all_orgs.await_count == 1:
            w._on_notify("")                                             # committed after this read began: the read may not see it
        return [{"_key": ORG}]
    provider.get_all_orgs = AsyncMock(side_effect=listing)
    w = worker_mod.start_for(provider, MagicMock())
    assert w is not None
    await w._orgs()
    await w._orgs()
    assert provider.get_all_orgs.await_count == 2


async def test_a_sweep_the_org_lock_holds_back_waits_for_the_poll_not_the_recheck(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A sweep after a purge runs every pass only while its pages run: one whose org another unit holds cannot run, so the worker
    tries again at the poll, not every recheck, and it does not rest past the poll either."""
    monkeypatch.setattr(gone, "run", GONE_RUN)
    monkeypatch.setattr(gone, "purge_apps", AsyncMock(return_value=0))
    held = AsyncMock(return_value=None)                                  # another unit holds the org
    monkeypatch.setattr(gone, "sweep", held)
    gone._fast.add(ORG)
    rig.worker.start()
    await asyncio.sleep(60)
    assert rig.worker.passes <= 60 / rig.worker._poll + 2, rig.worker.passes   # was a pass every recheck (about 200)
    assert held.await_count >= 60 / rig.worker._poll - 2, held.await_count     # and it keeps trying at the poll
    assert ORG in gone._fast                                             # the sweep is still owed


async def test_a_notification_ends_the_verifiers_rest(rig: Rig) -> None:
    """A connector enforced while the periodic verify rests is found within its floor, not at the end of the long rest."""
    rig.worker.start()
    await asyncio.sleep(20)                                              # resting: the listeners are trusted
    seen = len(rig.calls["verify"])
    rig.listeners[0].on_notify("")
    await asyncio.sleep(net.verify_rest(0.0) + 0.01)
    assert len(rig.calls["verify"]) == seen + 1, rig.since_start("verify")
