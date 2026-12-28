"""The projection worker: projects the change log and publishes the gauges. Woken by NOTIFY, with a safety poll.

``pipeshub_kg_changes`` is sent at commit by a write unit that changed the graph (flush.wake, coalesced); it only wakes
the worker, which reads the log itself, so a lost notification costs at most ``SAFETY_S`` (``poll_s`` while a listener is down). The projection is on: the connectors service starts the worker, which also takes each connector
to ``enforce`` (:mod:`bootstrap`), and refuses to start with a kg setting it does not understand, ``PG_KG_PROJECT=0`` among them (:func:`start_for`).
"""
from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import math
import os
import time
import uuid
from typing import TYPE_CHECKING

from app import platform_events
from app.core.db import notify
from app.core.org_context import bind, spawn_detached
from app.services.graph_db.postgres import connector_stats, record_status
from app.services.graph_db.postgres.kg import (
    bootstrap,
    catchup,
    counts,
    depth,
    flush,
    gone,
    legacy,
    net,
    restamp,
)
from app.services.graph_db.postgres.kg.drainer import PAGE, _ctx, drain_or_retry, lag
from app.services.pg_runtime import PgListener

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.core.db import KernelDB, Tx

logger = logging.getLogger(__name__)
CHANNELS = ("pipeshub_kg_changes", "pipeshub_kg_restamp")

RECHECK_S = 0.3
POLL_S = 5.0
SAFETY_S = 60.0                                    # the longest idle rest while every listener is up: what no notification announces waits at most this
STOP_TIMEOUT_S = 10.0                              # how long stop() lets the pass in flight end before it cancels it
MAX_DOUBLINGS = 8                                  # RECHECK_S * 2**8 is past any sensible poll interval
DRAIN_S = 30.0                                     # how long a pass drains one org's log before it goes on: a log that is never empty must not hold up the other orgs nor the pass's other work


class KgWorker:
    """``orgs()`` names the organisations to serve (one in the open-source edition). ``dsn``: a direct address to LISTEN on; without one the worker only polls."""

    def __init__(self, db: KernelDB, orgs: Callable[[], Awaitable[list[str]]], *, dsn: str | None = None, poll_s: float = POLL_S, page: int = PAGE,
                 stale_ms: int = restamp.STALE_MS, batch: int | None = None, orgs_changed: Callable[[], None] | None = None) -> None:
        """``orgs_changed``: told when a writer's notification arrives, so that a cached ``orgs()`` reads the list again (the write may be a new org's first)."""
        self._db, self._orgs, self._dsn, self._poll, self._page, self._stale, self._batch = db, orgs, dsn, poll_s, page, stale_ms, batch
        self._orgs_changed = orgs_changed
        self.id = f"kg-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        self._wake = asyncio.Event()
        self._boot_wake, self._depth_wake, self._verify_wake, self._jobs_wake = asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
        self._heard = False                                # this worker's own probe came back since the listeners (re)connected: they deliver its writers' notifications
        self._probed = False                               # this worker's own notification was sent since then
        self._listeners: list[PgListener] = []
        self._demotes: set[asyncio.Task] = set()
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._verify_states: dict[tuple[str, str], net.VerifyState] = {}      # each enforced connector's turn and verify in progress (net)
        self._verify_task: asyncio.Task | None = None
        self._due: dict[tuple[str, str], float] = {}        # when a connector may next be taken to enforce (bootstrap)
        self._turns: dict[tuple[str, str], asyncio.Task] = {}     # the connectors' bootstrap turns in flight, which may outlast a pass (bootstrap)
        self._boot_task: asyncio.Task | None = None
        self._restamp_task: asyncio.Task | None = None
        self._catchup_task: asyncio.Task | None = None
        self._depth_task: asyncio.Task | None = None
        self._depth_state = depth.DueState()
        self.passes = 0                                    # loop iterations done (tests wait on it)

    def _on_demote(self, payload: str) -> None:
        """Another process (the query service, which cannot write kg) saw kg differ from the walk and asks for the connector to go back to the walk."""
        task = spawn_detached(net.demote_requested(self._db, self._orgs, payload), name="kg-demote")
        self._demotes.add(task)
        task.add_done_callback(self._demotes.discard)
        task.add_done_callback(lambda _t: self._wake_all())          # the request row it wrote is acted on by the next pass

    def _on_notify(self, payload: str) -> None:
        if payload == self.id:
            # Only the probe proves delivery: it went out through the writers' database, which another payload on this listener (PG_LISTEN_URL may name
            # another database) does not show. It announces no work.
            self._heard = True
            return
        if self._orgs_changed is not None:
            self._orgs_changed()
        self._wake_all()

    def _relisten(self) -> None:
        """A listener connected again or lost its connection: it proves it delivers again before the long rest trusts it."""
        self._heard = self._probed = False
        self._wake_all()

    def _wake_all(self) -> None:
        for wake in (self._wake, self._boot_wake, self._depth_wake, self._verify_wake, self._jobs_wake):
            wake.set()

    def _listening(self) -> bool:
        return bool(self._listeners) and all(ln.healthy() for ln in self._listeners)

    def _idle_s(self, floor: float, due_in: float = SAFETY_S) -> float:
        """How long a loop with nothing to do rests: ``floor`` (its usual rest) unless every listener is up and one has delivered a notification since it
        connected. Then a notification ends the rest, so it lasts until the loop's next work due by time, at most SAFETY_S. A listener that loses its
        connection wakes the loops (``on_lost``). Up is not enough: a LISTEN through a transaction pooler succeeds and answers its pings, and hears nothing."""
        if not self._heard or not self._listening():
            return floor
        return max(floor, min(SAFETY_S, due_in))

    async def _probe(self) -> None:
        """One notification of this worker's own, once per connection, so that a listener that delivers is trusted without waiting for a writer. One that
        could not be sent (no org to send it as, or a failed unit) is sent again at the next idle pass. ``_probed`` is set first so that a reconnect during
        the send, which clears it, has the new connection probed too."""
        self._probed = True
        try:
            orgs = await self._orgs()
            if not orgs:
                self._probed = False
                return

            async def go(tx: Tx) -> None:
                await notify(tx, CHANNELS[0], self.id)
            with bind(_ctx(orgs[0])):
                await self._db.run(go, write=True)
        except BaseException:
            self._probed = False
            raise

    async def _rest(self, wake: asyncio.Event | None, floor: float, due_in: Callable[[float], float]) -> None:
        """A side loop's rest after a pass that made nothing: ``floor`` first, as before, so a burst of notifications runs it no more often; then, while the
        listeners are trusted (looked at after the floor), until a notification, its next due (``due_in(now)``) or the safety net."""
        loop = asyncio.get_running_loop()
        began, due = loop.time(), due_in(time.monotonic())
        await self._pause(floor)
        more = self._idle_s(floor, due) - (loop.time() - began)
        if more > 0:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for((wake or self._stop).wait(), more)

    def _verify_due_in(self, now: float) -> float:
        return min((-math.inf if st.cursor is not None else st.due - now for st in self._verify_states.values()), default=SAFETY_S)

    async def run_once(self) -> int:
        """One pass over every org: drain the change log, finish the claimable restamp jobs, fold the counters and publish the gauges. Returns the log rows projected plus the jobs finished. Each phase has
        its own error handling: a log that cannot be drained (``drain_or_retry`` counts it and leaves the rows) must not keep records hidden, and jobs that fail must not stop the projection."""
        rows = 0
        orgs = await self._orgs()
        gone.retain(orgs)
        for org in orgs:
            if self._stop.is_set():
                break                                      # what is left stays in the log for the next start
            try:
                rows += await net.demote_pending(self._db, org)      # before the drain: a request row is a change the drain would take
            except Exception:
                logger.exception("kg demotion requests failed for an org; retrying")
            rows += await drain_or_retry(self._db, org, page=self._page, stop=self._stop, seconds=DRAIN_S)
            if self._stop.is_set():
                break                                      # shutting down: no new unit for the gauges
            if self._restamp_task is None:                # a started worker restamps in a loop of its own (_restamp_loop)
                rows += await self._restamp(org)
                if self._stop.is_set():
                    break                                  # shutting down: no new unit for the gauges
            try:
                rows += await counts.run(self._db, org, stop=self._stop)
            except Exception:
                logger.exception("kg counters failed for an org; retrying")
            if self._stop.is_set():
                break
            try:
                rows += await gone.run(self._db, org, stop=self._stop)
            except Exception:
                logger.exception("kg cleanup of gone nodes failed for an org; retrying")
            if self._stop.is_set():
                break
            try:
                rows += await connector_stats.run(self._db, org, stop=self._stop)
            except Exception:
                logger.exception("connector stats counts failed for an org; retrying")
            if self._stop.is_set():
                break
            try:
                rows += await record_status.run(self._db, org, stop=self._stop)
            except Exception:
                logger.exception("reading the record statuses of an org failed; retrying")
            if self._stop.is_set():
                break
            if self._boot_task is None:                   # a started worker brings its connectors to enforce in a loop of its own (_bootstrap_loop)
                try:
                    rows += await bootstrap.bring_to_enforce(self._db, org, self._due, self._stop, self._turns)
                except Exception:
                    logger.exception("kg bootstrap failed for an org; retrying")
                if self._stop.is_set():
                    break
            try:
                with bind(_ctx(org)):
                    async with self._db.uow() as tx:
                        await legacy.publish(tx, org)
            except Exception:
                logger.exception("kg gauges failed for an org; retrying")
        return rows

    async def _restamp(self, org: str) -> int:
        """Finish the org's claimable restamp jobs; the jobs finished."""
        try:
            return await restamp.run_jobs(self._db, org, self.id, stale_ms=self._stale, batch=self._batch, stop=self._stop)
        except Exception:
            logger.exception("kg restamp jobs failed for an org; retrying")
            return 0

    async def _more(self) -> bool:
        for org in await self._orgs():
            if await lag(self._db, org):
                return True
        return False

    def _backoff(self, stuck: int) -> float:
        """Seconds to wait after ``stuck`` passes in a row that found rows and took none: doubling from RECHECK_S, never past ``poll_s`` (the exponent is capped, so it cannot overflow)."""
        return min(RECHECK_S * 2 ** min(stuck, MAX_DOUBLINGS), self._poll)

    async def _pause(self, seconds: float) -> None:
        """Sleep, unless the worker is stopped meanwhile (a wake-up from the listener does not end it)."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._stop.wait(), seconds)

    async def _once(self, stuck: int) -> int:
        """One iteration of the loop; returns the new ``stuck``."""
        self._wake.clear()
        rows = await self.run_once()
        self.passes += 1
        if rows:
            return 0                                   # more may have arrived while this pass ran
        await self._pause(RECHECK_S)                   # a wake-up the writers coalesced away (flush.wake) is covered by one more look
        if self._wake.is_set() or gone.sweeping():
            return stuck
        if await self._more():                         # rows are waiting and the pass took none: it gave up (or failed); try again, further apart each time
            await self._pause(self._backoff(stuck + 1))
            return stuck + 1
        if not self._heard and not self._probed and self._listening():
            await self._probe()                        # heard at once when the listeners deliver: the wait below ends and the next one is long
        with contextlib.suppress(asyncio.TimeoutError):
            # a sweep the org lock held back is tried again at the poll: nothing announces that the other unit ended
            await asyncio.wait_for(self._wake.wait(), self._poll if gone.held() else self._idle_s(self._poll))
        return 0

    async def _loop(self) -> None:
        stuck = 0
        while not self._stop.is_set():
            try:
                stuck = await self._once(stuck)
            except Exception:
                platform_events.emit("knowledge_graph.worker.iteration_failed", stage="worker")
                logger.exception("kg worker iteration failed; continuing")
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._stop.wait(), self._poll)

    async def _restamp_loop(self) -> None:
        """The restamp jobs, in a task of their own: what a job hides stays hidden until it is done, however long the log is that the pass drains meanwhile."""
        while not self._stop.is_set():
            self._jobs_wake.clear()
            done = 0
            try:
                for org in await self._orgs():
                    if not self._stop.is_set():
                        done += await self._restamp(org)
            except Exception:
                platform_events.emit("knowledge_graph.worker.iteration_failed", stage="restamp")
                logger.exception("kg restamp iteration failed; continuing")
            if not done and not self._stop.is_set():
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._jobs_wake.wait(), self._idle_s(self._poll))      # a job is announced at the commit that adds it

    async def _catchup_loop(self) -> None:
        """A log past replaying is caught up with by copying its connectors again (``catchup.run``), in a task of its own: it takes as long as a copy does."""
        while not self._stop.is_set():
            try:
                for org in await self._orgs():
                    if not self._stop.is_set():
                        await catchup.run(self._db, org, stop=self._stop)
            except Exception:
                platform_events.emit("knowledge_graph.worker.iteration_failed", stage="catchup")
                logger.exception("kg catch-up iteration failed; continuing")
            await self._pause(catchup.CHECK_S)

    async def _verify_loop(self) -> None:
        """The periodic verify of the enforced connectors (``net.verify_due``), in a task of its own."""
        while not self._stop.is_set():
            self._verify_wake.clear()
            t0 = time.monotonic()
            try:
                for org in await self._orgs():
                    await net.verify_due(self._db, org, self._verify_states, self._stop)
            except Exception:
                platform_events.emit("knowledge_graph.worker.iteration_failed", stage="verify")
                logger.exception("kg verify iteration failed; continuing")
            # a notification (a connector newly enforced) or a lost listener ends the long rest, after the verify's own floor
            await self._rest(self._verify_wake, net.verify_rest(time.monotonic() - t0), self._verify_due_in)

    async def _depth_loop(self) -> None:
        """The connectors' stored depths (``depth.run_due``), in a task of their own: a walk of a large connector takes minutes and must not hold up the drain."""
        while not self._stop.is_set():
            self._depth_wake.clear()
            made = 0
            try:
                orgs = await self._orgs()
            except Exception:
                platform_events.emit("knowledge_graph.worker.iteration_failed", stage="depth")
                logger.exception("kg depth iteration failed; continuing")
                orgs = []
            for org in orgs:
                if self._stop.is_set():
                    break
                try:                                       # as in run_once: one org's failure holds up no other org
                    made += await depth.run_due(self._db, org, self._depth_state, self._stop)
                except Exception:
                    platform_events.emit("knowledge_graph.worker.iteration_failed", stage="depth")
                    logger.exception("kg depth recompute failed for an org; retrying")
            if not made:
                await self._rest(self._depth_wake, self._poll, self._depth_state.due_in)

    async def _bootstrap_loop(self) -> None:
        """The connectors' turns (``bootstrap.bring_to_enforce``), in a task of their own: a drain of the pass that waits for the lock of a connector whose verify is in flight
        must not hold up the turns of the others."""
        while not self._stop.is_set():
            self._boot_wake.clear()
            began = time.monotonic()
            made = 0
            try:
                orgs = await self._orgs()
            except Exception:
                platform_events.emit("knowledge_graph.worker.iteration_failed", stage="bootstrap")
                logger.exception("kg bootstrap iteration failed; continuing")
                orgs = []
            for org in orgs:
                if self._stop.is_set():
                    break
                try:                                       # as in run_once: one org's failure holds up no other org
                    made += await bootstrap.bring_to_enforce(self._db, org, self._due, self._stop, self._turns)
                except Exception:
                    platform_events.emit("knowledge_graph.worker.iteration_failed", stage="bootstrap")
                    logger.exception("kg bootstrap failed for an org; retrying")
            if not made:
                await self._rest(self._boot_wake, self._poll, functools.partial(bootstrap.next_turn_in, self._due, since=began))

    def _died(self, task: asyncio.Task) -> None:
        if not task.cancelled() and task.exception() is not None:
            logger.error("kg worker task ended", exc_info=task.exception())

    def start(self) -> None:
        if self._dsn:
            self._listeners = [PgListener(self._dsn, ch, self._on_notify, on_reconnect=self._relisten, on_lost=self._relisten) for ch in CHANNELS]
            self._listeners.append(PgListener(self._dsn, net.CHANNEL, self._on_demote, on_reconnect=self._relisten, on_lost=self._relisten))
            for ln in self._listeners:
                ln.start()
        self._task = spawn_detached(self._loop(), name="kg-worker")
        self._task.add_done_callback(self._died)
        self._verify_task = spawn_detached(self._verify_loop(), name="kg-verify")       # apart from the drain: a slow verify never holds a projection
        self._boot_task = spawn_detached(self._bootstrap_loop(), name="kg-bootstrap")
        self._boot_task.add_done_callback(self._died)
        self._depth_task = spawn_detached(self._depth_loop(), name="kg-depth")
        self._depth_task.add_done_callback(self._died)
        self._restamp_task = spawn_detached(self._restamp_loop(), name="kg-restamp")
        self._restamp_task.add_done_callback(self._died)
        self._catchup_task = spawn_detached(self._catchup_loop(), name="kg-catchup")
        self._catchup_task.add_done_callback(self._died)

    async def stop(self) -> None:
        self._stop.set()
        self._wake_all()
        for ln in self._listeners:
            await ln.stop()
        for t in (*self._demotes, self._verify_task, self._boot_task, self._depth_task):      # the bootstrap loop only waits on its turns: they end (or are cut) below
            if t is not None:
                t.cancel()
        await asyncio.gather(*(t for t in (*self._demotes, self._verify_task, self._boot_task, self._depth_task) if t is not None), return_exceptions=True)
        await net.shutdown()
        running = (self._task, self._restamp_task, self._catchup_task, *self._turns.values())     # the pass, the jobs, the catch-up, and the turns carried over from earlier passes
        inflight = [t for t in running if t is not None]
        if inflight:
            await asyncio.wait(inflight, timeout=STOP_TIMEOUT_S)      # a batch or a verify in flight ends by itself; past the limit it is cut
        left = [t for t in inflight if not t.done()]
        if left:
            logger.warning("kg worker did not stop within %.0f s: cancelling its pass and turns in flight (what they had not committed is redone at the next start)", STOP_TIMEOUT_S)
            for t in left:
                t.cancel()
            for t in left:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t


def start_for(graph_provider: object, logger: logging.Logger) -> KgWorker | None:
    """The worker of the connectors service: started when the graph is PostgreSQL, else None (Neo4j and ArangoDB never reach this). It serves every org of the graph. Two processes
    (replicas) may each start one: a page of an org's log is taken under an advisory lock (``drainer.drain``), restamp jobs are claimed, and a promotion verifies under the connector's
    lock, so they never apply a change twice; the second only waits its turn. A kg setting it does not understand raises ``ValueError`` (``flush.check_env``), and the service does
    not start: with ``PG_KG_PROJECT=0`` no copy would ever be made and every source that holds data would stay "preparing"."""
    from app.core.org_context import system
    from app.services.graph_db.postgres.provider import PostgresGraphProvider
    from app.services.pg_runtime import listen_dsn
    if not isinstance(graph_provider, PostgresGraphProvider):
        return None
    flush.check_env()

    listed: tuple[float, int, list[str]] | None = None
    changes = 0

    async def orgs() -> list[str]:
        """The orgs, read at most once per poll for all the worker's loops, and again after a writer's notification: an idle worker rests past the poll,
        and the expiry of this list wakes nothing, so a new org whose first write came just after a read would otherwise wait for the safety net."""
        nonlocal listed
        if listed is None or listed[1] != changes or time.monotonic() - listed[0] >= POLL_S:
            seen = changes                                 # a notification during the read may be of a write the read did not see
            with system("kg_worker"):
                docs = await graph_provider.get_all_orgs(active=False)
            listed = (time.monotonic(), seen, [str(o.get("_key") or o["id"]) for o in docs if o.get("_key") or o.get("id")])
        return list(listed[2])

    def changed() -> None:
        nonlocal changes
        changes += 1
    worker = KgWorker(graph_provider._db, orgs, dsn=listen_dsn(), orgs_changed=changed)
    worker.start()
    logger.info("kg worker started (projection of the typed graph)")
    return worker
