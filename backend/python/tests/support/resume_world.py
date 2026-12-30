"""A fleet of simulated connector-service pods running the real boot resume, for the model and the integration tests.

What is real: ``connectors_main._build_connectors``, ``_resume_phase``, ``_start_services_after_resume``,
``_publish_startup_resync``, ``ResumeClaim`` and the claim store the caller gives (``PgResumeClaimStore`` over a fake server,
or a real Redis or PostgreSQL). What is faked: the graph (rows a test sets), the connector's construction, the dispatcher
(it publishes an event), the consumer (it redeems the licence in the store and starts a run), the Kafka consumers' start.

The run model: an event arrives after ``consumer_lag``; with a run in flight it is
dropped when it predates the run, else a back-to-back run follows; the run's first status write comes ``row_lag`` later and
stamps ``lastSyncStartedAtTimestamp`` from the store's clock.
"""
from __future__ import annotations

import asyncio
import collections
import contextlib
import contextvars
import copy
import logging
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.sync import resume_claim as rc
from app.connectors.core.sync.resume_claim import (
    ResumeClaimStore,
    StoreUnavailable,
)
from app.connectors.core.sync.sync_dispatcher import SubmitResult

LOG = logging.getLogger("resume_world")
_POD: contextvars.ContextVar[int] = contextvars.ContextVar("resume_world_pod", default=-1)


class VLoop(asyncio.SelectorEventLoop):
    """An event loop whose time is virtual: it never sleeps, it jumps to the next timer."""

    def __init__(self) -> None:
        super().__init__()
        self._vt = 0.0
        orig = self._selector.select

        def select(timeout: float | None = None) -> Any:  # noqa: ANN401
            if timeout is None:
                return orig(0)
            if timeout > 0:
                self._vt += timeout
            return orig(0)

        self._selector.select = select  # type: ignore[method-assign]

    def time(self) -> float:
        return self._vt


def run_virtual(coro_fn: Any) -> Any:  # noqa: ANN401
    """Run ``coro_fn()`` on a virtual-time loop (a 30 minute scenario takes seconds)."""
    loop = VLoop()
    asyncio.set_event_loop(loop)
    try:
        return loop.run_until_complete(coro_fn())
    finally:
        for t in asyncio.all_tasks(loop):
            t.cancel()
        with contextlib.suppress(Exception):
            loop.run_until_complete(asyncio.sleep(0))
        loop.close()
        asyncio.set_event_loop(None)


@dataclass
class Pod:
    index: int
    boot_at: float
    container: Any = None
    store: ResumeClaimStore | None = None
    tasks: list[asyncio.Task] = field(default_factory=list)
    crashed: bool = False
    frozen_until: float = 0.0
    consumers_up_at: float | None = None
    up: asyncio.Event = field(default_factory=asyncio.Event)
    skew: float = 0.0  # this pod's wall clock minus the store's
    boot_task: asyncio.Task | None = None
    started_at: float = 0.0  # loop time when this pod began to boot
    phase_b: asyncio.Task | None = None
    returned_at: float | None = None  # when ``_start_services_after_resume`` returned (consumers up, drain done)
    proc: Any = None  # the pod's own process state in resume_claim (``real_open`` worlds)


class World:
    def __init__(
        self,
        ids: list[str],
        *,
        pods: int = 2,
        stagger: float = 0.0,
        open_store: Any = None,  # noqa: ANN401 - async (pod_index) -> ResumeClaimStore | None
        store_now_ms: Any = None,  # noqa: ANN401 - () -> the store's clock in ms
        webhook: set[str] | None = None,
        flagged: set[str] | None = None,
        queued: set[str] | None = None,
        no_stamp: set[str] | None = None,
        consumer_lag: float = 1.0,
        row_lag: float = 1.0,
        run_seconds: float = 60.0,
        publish_seconds: float = 0.05,
        graph_read: float = 0.05,
        init_seconds: float = 0.7,
        skews: list[float] | None = None,
        virtual: bool = True,
        redeliver_after: float | None = None,
        real_open: bool = False,  # drive the product's own boot: its ``_open_claim_store`` and ``ResumeClaimStore.open``, ``_sweep_stale_state``, per-pod process state
        local_coordinator: bool = False,  # OSS's coordinator: it reports no liveness; one per pod (a process admits only what it runs)
        heartbeat: bool = True,  # a run beats through the product's ``_touch_while_running`` (False: a run that never beats, which reads dead after a stale window)
        consumer_pod: Any = None,  # noqa: ANN401 - (connector id, publishing pod) -> the pod whose consumer takes the event (default: the publishing pod, else pod 0)
        stamp_write_gap: float = 0.0,  # time between a run taking its start stamp and the row carrying it (the write is in flight)
        stamp_pod: int = -1,  # the pod whose clock stamps the starts of runs the drain and users cause (-1: the store's clock)
        drain_repeats: bool = False,  # every drain pass publishes the QUEUED rows still flagged (the product's drain); default: the first pass only
        consumer_init: float = 0.0,  # time a consumer spends between redeeming and writing the first status (a zombie spends long)  # every licensed start event is delivered a second time this long after it was published
    ) -> None:
        self.ids = ids
        self.open_store = open_store
        self.store_now_ms = store_now_ms or (lambda: int(time.time() * 1000))
        self.webhook, self.flagged, self.queued, self.no_stamp = webhook or set(), flagged or set(), queued or set(), no_stamp or set()
        self.consumer_lag, self.row_lag, self.run_seconds = consumer_lag, row_lag, run_seconds
        self.publish_seconds, self.graph_read, self.init_seconds = publish_seconds, graph_read, init_seconds
        self.virtual = virtual
        self.redeliver_after = redeliver_after
        self.consumer_init = consumer_init
        self.drain_repeats = drain_repeats
        self.stamp_pod = stamp_pod
        self.real_open = real_open
        self._locals: dict[int, Any] = {}
        self.local_coordinator = local_coordinator
        self.heartbeat = heartbeat
        self.consumer_pod = consumer_pod
        self.superseded: list[tuple[str, float]] = []  # runs whose heartbeat was refused (another run or a repair took the row)
        self.live_repairs: list[tuple[str, float, int]] = []  # a stale repair written on a row whose run was alive
        self.dead_repairs: list[tuple[str, float, int]] = []
        self.killed_runs: list[tuple[str, float]] = []
        self.runs_die_with_writer = False  # a run whose writer pod crashes stops beating and leaves its row as it was
        self.live_licences: list[tuple[str, float]] = []  # licences the consumer BEGAN while the connector's run was alive (a concurrent start)
        self.refused_live: list[tuple[str, float]] = []  # licences the row fence refused because a run was alive (the catch-up went onto the row)
        self.stale_resets: list[str] = []  # rows the sweep reset from a running status to IDLE
        self.sweeps: list[tuple[int, int]] = []  # (pod, how far the pod's stamp clock is from the store's when the sweep ran)
        self.stamp_write_gap = stamp_write_gap
        self.start_stamps: dict[str, int] = {}  # the start time each run took, by connector
        self.pods = [Pod(i, i * stagger, skew=(skews or [0.0] * pods)[i]) for i in range(pods)]
        self.rows: dict[str, dict] = {}
        self.runs: dict[str, list[tuple[float, int]]] = collections.defaultdict(list)
        self.running: dict[str, float] = {}
        self.leases_unreadable = False  # the coordinator's store is down: the sync leases cannot be read
        self.resync_after: set[str] = set()
        self.events: dict[str, collections.deque] = collections.defaultdict(collections.deque)
        self._busy: set[str] = set()
        self.consumers_up = asyncio.Event() if False else None
        self.drained = False
        self.published = collections.Counter()
        self.log: collections.Counter = collections.Counter()
        self.dropped_licences = 0
        self._pending_redeliveries = 0
        self._pending_handlers = 0
        self.fault_task: asyncio.Task | None = None  # the scenario's fault: the world is not done while it runs
        self.fenced = 0  # deliveries the row's fence dropped
        self.unchecked_licences = 0
        self.queue_failed: list[str] = []
        self._consumer_tasks: set[asyncio.Task] = set()

    # -- rows ---------------------------------------------------------------------------------------------------------------
    def make_rows(self) -> None:
        now = self.store_now_ms()
        for c in self.ids:
            fl = c in self.flagged or c in self.queued
            self.rows[c] = {
                "_key": c, "id": c, "type": "S3", "scope": "personal", "createdBy": "u",
                "status": "QUEUED" if c in self.queued else "IDLE",
                "pendingResync": bool(fl),
                "lastSyncFinishedAtTimestamp": None if (fl and c in self.no_stamp) else (now - 500_000 if fl else now - 3_600_000),
                "lastSyncStartedAtTimestamp": now - 3_600_000,
            }

    def coordinator_of(self, pod: int) -> Any:  # noqa: ANN401
        """OSS's coordinator of one process: its leases are visible to that process only."""
        from app.connectors.core.sync.sync_coordinator import LocalSyncCoordinator

        proc = pod if pod >= 0 else 0
        if proc not in self._locals:
            self._locals[proc] = LocalSyncCoordinator(LOG)
        return self._locals[proc]

    # -- the fleet ----------------------------------------------------------------------------------------------------------------
    def _spawn(self, coro: Any, *, name: str | None = None) -> asyncio.Task:  # noqa: ANN401
        pod = _POD.get()

        async def wrapped() -> Any:  # noqa: ANN401
            _POD.set(pod)
            return await coro

        task = asyncio.get_running_loop().create_task(wrapped(), name=name)
        if 0 <= pod < len(self.pods):
            self.pods[pod].tasks.append(task)
        return task

    async def _frozen(self) -> None:
        await self.frozen_pod(_POD.get())

    async def frozen_pod(self, pod: int, *, kill: bool = True) -> None:
        """Hold the caller while pod ``pod`` is paused (GC, a stalled loop, SIGSTOP): nothing it does reaches the world."""
        if 0 <= pod < len(self.pods):
            p = self.pods[pod]
            remaining = p.frozen_until - asyncio.get_running_loop().time()
            if remaining > 0:
                await asyncio.sleep(remaining)
            if p.crashed and kill:
                raise asyncio.CancelledError

    def _graph(self) -> Any:  # noqa: ANN401
        w = self
        g = MagicMock()

        async def get_document(cid: str, collection: str, raise_on_error: bool = False) -> dict | None:
            await w._frozen()
            await asyncio.sleep(w.graph_read)
            r = w.rows.get(cid)
            return copy.deepcopy(r) if r is not None else None

        async def update_node(cid: str, collection: str, updates: dict) -> bool:
            w.rows[cid].update(updates)
            w.queue_failed.append(cid)
            return True

        g.get_all_orgs = AsyncMock(return_value=[{"_key": "o0"}])
        g.get_org_apps = AsyncMock(side_effect=lambda org: [copy.deepcopy(r) for r in w.rows.values()])
        g.get_users = AsyncMock(return_value=[{"id": "u1"}])
        async def update_node_fields_if_match(cid: str, collection: str, updates: dict, expected: dict, *a: Any, **k: Any) -> bool:  # noqa: ANN401
            row = w.rows.get(cid)
            if row is None or any(row.get(f) != v for f, v in expected.items()):
                return False
            row.update(updates)
            return True

        async def get_nodes_by_field_in(collection: str, field: str, values: list, fields: list) -> list:
            return [
                {"id": c, "orgId": "o0", **{f: r.get(f) for f in fields if f not in ("id", "orgId")}}
                for c, r in w.rows.items() if r.get(field) in values
            ]

        async def batch_upsert_nodes(payloads: list, collection: str) -> bool:
            """What the product's writers (``write_app_status``, the stale-state sweep, the user-link pass) write the row with. A run's
            start write can be slow to land (``stamp_write_gap``): the stamp is taken, the row shows it later."""
            for p in payloads:
                if "lastSyncStartedAtTimestamp" in p:
                    w.start_stamps[p["id"]] = p["lastSyncStartedAtTimestamp"]
                    await asyncio.sleep(w.stamp_write_gap)
                row = w.rows[p["id"]]
                if p.get("status") == "IDLE" and row.get("status") in ("SYNCING", "FULL_SYNCING"):
                    w.stale_resets.append(p["id"])
                row.update({k: v for k, v in p.items() if k != "id"})
            return True

        g.get_document = get_document
        g.get_nodes_by_field_in = get_nodes_by_field_in
        g.batch_upsert_nodes = batch_upsert_nodes
        g.update_node_fields_if_match = update_node_fields_if_match
        g.update_node = update_node
        return g

    class _Dispatcher:
        def __init__(self, world: World) -> None:
            self.w = world

        async def submit(self, spec: Any) -> SubmitResult:  # noqa: ANN401
            w = self.w
            await w._frozen()
            await asyncio.sleep(w.publish_seconds)
            await w._frozen()
            w.publish(spec.connector_id, f"p{_POD.get()}", spec.resume_licence, _POD.get(), spec.resume_over_run)
            return SubmitResult.ACCEPTED

    def publish(self, cid: str, by: str, token: str | None, pod: int, over: tuple[int, int] | None = None) -> None:
        self.published[cid] += 1
        event = (asyncio.get_running_loop().time(), by, token, pod, False, over)
        self.events[cid].append(event)
        if self.redeliver_after is not None and token is not None:
            self._pending_redeliveries += 1
            asyncio.get_running_loop().call_later(self.redeliver_after, self._redeliver, cid, event)
        if cid not in self._busy:
            self._busy.add(cid)
            t = asyncio.get_running_loop().create_task(self._consume(cid))
            self._consumer_tasks.add(t)
            t.add_done_callback(self._consumer_tasks.discard)

    def _redeliver(self, cid: str, event: tuple) -> None:
        """The broker delivers the event again to another consumer (a crash before the offset commit, a rebalance) while the first may
        still be running (a zombie): its own task, not behind the first delivery."""
        self._pending_redeliveries -= 1
        again = (asyncio.get_running_loop().time(), *event[1:4], True, event[5])
        self._pending_handlers += 1

        async def go() -> None:
            _POD.set(-1)
            try:
                await self._handle(cid, again)
            finally:
                self._pending_handlers -= 1

        t = asyncio.get_running_loop().create_task(go())
        self._consumer_tasks.add(t)
        t.add_done_callback(self._consumer_tasks.discard)

    async def _consume(self, cid: str) -> None:
        _POD.set(-1)  # a consumer belongs to no pod: it must not be paused or killed with the pod that published the event
        try:
            while self.events[cid]:
                if not any(p.up.is_set() for p in self.pods):
                    waits = [asyncio.ensure_future(p.up.wait()) for p in self.pods]
                    await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
                    for w in waits:
                        w.cancel()
                event = self.events[cid][0]
                await asyncio.sleep(max(0.0, event[0] + self.consumer_lag - asyncio.get_running_loop().time()))
                self.events[cid].popleft()
                await self._handle(cid, event)
        except Exception:
            LOG.exception("the consumer of %s failed", cid)
            self.log["consumer_errors"] += 1
            raise
        finally:
            self._busy.discard(cid)

    async def _handle(self, cid: str, event: tuple) -> None:
        req, by, token, pod, redelivered, over = event
        proc = (self.consumer_pod(cid, pod) if self.consumer_pod is not None else pod) if self.local_coordinator else -1
        coord = self.coordinator_of(proc) if self.local_coordinator else None
        lease = None
        if token is not None:
            verdict = None
            while verdict is None:
                store = next((p.store for p in ([self.pods[pod], *self.pods]) if p.store is not None and not p.crashed), None)
                try:
                    verdict = await store.redeem(cid, token) if store is not None else None
                except StoreUnavailable:
                    verdict = None
                if verdict is None:
                    self.unchecked_licences += 1
                    await asyncio.sleep(5)
            if not verdict:
                self.dropped_licences += 1
                return
            # The consumer's init (OAuth, a live connection test) comes before the fence; a zombie spends long here.
            if not redelivered:
                await asyncio.sleep(self.consumer_init)  # only the first delivery is the slow one (the zombie)
            if coord is not None:
                # Admission is per process, as in OSS: this process's coordinator knows only the runs it holds a lease for.
                from app.connectors.core.sync.sync_coordinator import Admission

                admission, lease = await coord.begin(cid)
                if admission is not Admission.GRANTED:
                    self.log["held_here"] += 1
                    self.resync_after.add(cid)  # the product records pendingResync and the run's finish hands it back
                    return
            began = None
            while began is None:
                began = await rc.begin_licence(self._graph_shared(), cid, token, "SYNCING", over_run=over)
                if began is None:
                    await asyncio.sleep(5)
            if began == rc.LIVE_RUN:
                self.refused_live.append((cid, round(asyncio.get_running_loop().time(), 1)))
                self.resync_after.add(cid)  # the row carries the catch-up (pendingResync); the run's finish hands it back
                if lease is not None:
                    await coord.end(lease)
                return
            if not began:
                self.fenced += 1
                if lease is not None:
                    await coord.end(lease)
                return
            if cid in self.running:
                self.live_licences.append((cid, round(asyncio.get_running_loop().time(), 1)))  # a licence BEGUN on a connector whose run is alive: two runs at once
        if cid in self.running:
            if lease is not None:
                await coord.end(lease)
            if req <= self.running[cid]:
                self.log["dropped_served"] += 1
            else:
                self.resync_after.add(cid)
                self.log["back_to_back"] += 1
            return
        self._start_run(cid, by, lease, proc)

    def _start_run(self, cid: str, by: str, lease: Any = None, proc: int = -1) -> None:  # noqa: ANN401
        """A run: its lease (the coordinator's, of the process it runs in), then the product's own start write
        (``write_app_status(run_started=True)``, which takes the start stamp through ``run_start_stamp`` and marks the clock it is on), a
        body of ``run_seconds`` that beats through the product's ``_touch_while_running`` (and stops when a beat is refused), and its finish."""
        from app.connectors.core.sync import sync_runner as sr
        from app.connectors.core.sync.sync_runner import write_app_status

        loop = asyncio.get_running_loop()
        t = loop.time()
        self.running[cid] = t
        self.runs[cid].append((round(t, 1), int(by[1:]) if by[1:].isdigit() else -1))
        row = self.rows[cid]

        pod_of_run = self.stamp_pod if by in ("drain", "user") and self.stamp_pod >= 0 else None
        run_proc = pod_of_run if pod_of_run is not None else proc
        w = self

        async def run() -> None:
            nonlocal lease
            coord = w.coordinator_of(run_proc) if w.local_coordinator else None
            if coord is not None and lease is None:
                _, lease = await coord.begin(cid)  # OSS's coordinator: the lease this process holds while the run is alive
            await asyncio.sleep(w.row_lag)
            if pod_of_run is not None:
                _POD.set(pod_of_run)  # the run stamps its start on that pod's clock until its store is open (``run_start_stamp``)
                if w.real_open:
                    rc._PROCESS_VAR.set(w.pods[pod_of_run].proc)
            # A consumer belongs to no pod: with no pod to stamp on, its run starts at the store's clock (the clock is the model's input; the
            # writer and the marks it adds are the product's).
            at = None if pod_of_run is not None else w.store_now_ms()
            await write_app_status(w._graph_shared(), LOG, cid, "SYNCING", run_started=True, raise_on_error=True, at_ms=at)
            row["pendingResync"] = False
            started_at = row["lastSyncStartedAtTimestamp"]
            done = asyncio.Event()
            sup: list = []
            beat = None
            if w.heartbeat:
                beat = loop.create_task(sr._touch_while_running(w._graph_shared(), cid, started_at, "SYNCING", done, lambda: sup.append(1), LOG))
            end = loop.time() + max(0.0, w.run_seconds - w.row_lag)
            killed = False
            while loop.time() < end and not sup:
                await asyncio.sleep(min(5.0, max(0.01, end - loop.time())))
                if w.runs_die_with_writer and pod_of_run is not None and w.pods[pod_of_run].crashed:
                    killed = True  # the writer process is gone: its run stops beating and its row stays as it was
                    break
            done.set()
            if beat is not None:
                await beat
            if killed:
                w.killed_runs.append((cid, round(loop.time(), 1)))
                del w.running[cid]
                return
            if sup:
                w.superseded.append((cid, round(loop.time(), 1)))
            elif row.get("lastSyncStartedAtTimestamp") == started_at and row.get("status") == "SYNCING":
                row["status"] = "IDLE"
                row["lastSyncFinishedAtTimestamp"] = w.store_now_ms()
            del w.running[cid]
            if lease is not None:
                await coord.end(lease)
            # The run's finish hands back what was declined while it ran (``_reissue_pending_resync``): the flag on the row, or an event a
            # peer's consumer held back.
            if cid in w.resync_after or row.get("pendingResync"):
                w.resync_after.discard(cid)
                row["pendingResync"] = False
                w.publish(cid, "resync_after", None, run_proc)

        loop.create_task(run())

    # -- running ------------------------------------------------------------------------------------------------------------------
    @contextlib.contextmanager
    def patched(self) -> Any:  # noqa: ANN401
        import app.connectors_main as cm

        w = self
        MagicMock()

        async def start_consumers(app_container: Any, graph_provider: Any) -> list:  # noqa: ANN401
            w.pods[_POD.get()].consumers_up_at = asyncio.get_running_loop().time()
            w.pods[_POD.get()].up.set()
            return []

        async def drain(graph_provider: Any, logger: Any) -> None:  # noqa: ANN401
            if not w.drained:
                w.drained = True
                for c, r in list(w.rows.items()):
                    if r["status"] == "QUEUED":
                        w.publish(c, "drain", None, -1)
            elif w.drain_repeats:
                for c, r in list(w.rows.items()):
                    if r["status"] == "QUEUED" and r.get("pendingResync"):
                        r["pendingResync"] = False  # cleared once the re-issue is accepted, as the product's drain does
                        w.publish(c, "drain", None, -1)

        async def is_webhook(cls_or_cfg: Any, *a: Any) -> bool:  # noqa: ANN401
            return a[-1] in w.webhook

        async def open_claim_store(app_container: Any, logger: Any) -> ResumeClaimStore | None:  # noqa: ANN401
            from app.connectors.core.sync.resume_claim import OPEN_RETRY_SECONDS
            from app.connectors.core.sync.resume_claim import STATUS as RESUME_STATUS

            while True:
                try:
                    store = await w.open_store(_POD.get())
                    w.pods[_POD.get()].store = store
                    return store
                except (StoreUnavailable, ConnectionError, OSError):
                    RESUME_STATUS.store_shut_since = RESUME_STATUS.store_shut_since or asyncio.get_running_loop().time()
                    await asyncio.sleep(OPEN_RETRY_SECONDS)

        real_sweep = cm.reset_stale_sync_state

        async def reset_stale(graph_provider: Any, logger: Any) -> None:  # noqa: ANN401 - the product's body, over the World's rows
            w.sweeps.append((_POD.get(), rc.coordination_now_ms() - w.store_now_ms()))
            await real_sweep(graph_provider, logger)

        async def create_store(cls: Any, logger: Any) -> ResumeClaimStore:  # noqa: ANN401
            store = await w.open_store(_POD.get())
            w.pods[_POD.get()].store = store
            return store

        scoped = AsyncMock(return_value=(MagicMock(), MagicMock()))
        shim = SimpleNamespace(time=lambda: self._wall(), monotonic=lambda: asyncio.get_running_loop().time())
        patches = [
            patch("app.connectors_main.scope_org_resources", scoped),
            patch.object(ConnectorFactory, "initialize_connector", AsyncMock(side_effect=self._init_connector)),
            patch.object(ConnectorFactory, "create_and_start_sync", AsyncMock(side_effect=self._create_connector)),
            patch.object(ConnectorFactory, "is_webhook_sync_strategy", AsyncMock(side_effect=lambda cs, cid: cid in w.webhook)),
            patch.object(ConnectorFactory, "is_manual_sync_strategy", AsyncMock(return_value=False)),
            patch("app.connectors_main.get_dispatcher", lambda: World._Dispatcher(w)),
            patch("app.connectors_main.spawn_detached", self._spawn),
            *([] if self.real_open else [patch("app.connectors_main._open_claim_store", open_claim_store)]),
            *([
                patch("app.connectors_main.reset_stale_sync_state", reset_stale),
                patch("app.connectors_main.MessagingUtils._get_redis_config", AsyncMock(return_value=None)),
                patch("app.services.redis.connection_provider_factory.default_redis_mode", lambda: "postgres"),
                patch("app.services.redis.connection_provider_factory.uses_pg_state", lambda: True),
                patch.object(rc.PgResumeClaimStore, "create", classmethod(create_store)),
            ] if self.real_open else []),
            patch("app.connectors_main.start_kafka_consumers", start_consumers),
            patch("app.connectors_main.drain_queued_syncs", drain),
            *([patch("app.connectors.core.sync.sync_coordinator._safe_limit", lambda logger: 10**6)] if self.local_coordinator else []),  # capacity is not under test
            patch("app.connectors_main.get_coordinator", (lambda: self.coordinator_of(_POD.get())) if self.local_coordinator else (lambda: self._Coordinator(w))),
            patch("app.core.org_context.spawn_detached", self._spawn),
            patch("app.connectors_main.connector_init_lock", self._init_lock),
            patch("app.connectors_main.get_data_entities_processor_cls", lambda: None),
        ]
        if self.virtual:
            patches.append(patch.object(rc, "time", shim))
        for p in patches:
            p.start()
        try:
            yield self
        finally:
            for p in reversed(patches):
                p.stop()

    class _Coordinator:
        """The sync leases as the fleet sees them: one is held while a run is alive (``World.running``); a crashed pod's lapses."""

        reports_liveness = True

        def __init__(self, world: World) -> None:
            self._world = world

        async def peek_many(self, connector_ids: Any) -> set[str]:  # noqa: ANN401
            if self._world.leases_unreadable:
                raise ConnectionError("the lease store is down")
            return {c for c in connector_ids if c in self._world.running}

        def is_running_here(self, connector_id: str) -> bool:
            return connector_id in self._world.running

    def _wall(self) -> float:
        pod = _POD.get()
        skew = self.pods[pod].skew if 0 <= pod < len(self.pods) else 0.0
        return (self.store_now_ms() / 1000.0) + skew

    _locks: dict[tuple[int, str], asyncio.Lock] = {}

    def _init_lock(self, cid: str) -> asyncio.Lock:
        return self._locks.setdefault((_POD.get(), cid), asyncio.Lock())

    async def _init_connector(self, *a: Any, **k: Any) -> Any:  # noqa: ANN401
        return MagicMock()

    async def _create_connector(self, *a: Any, **k: Any) -> tuple[Any, Any]:  # noqa: ANN401
        from app.connectors.core.sync.resume_claim import StartOutcome

        return MagicMock(), StartOutcome.NOT_REQUESTED

    async def boot_pod(self, i: int) -> None:
        from app.connectors_main import _start_services_after_resume

        p = self.pods[i]
        _POD.set(i)
        p.started_at = asyncio.get_running_loop().time()
        await asyncio.sleep(p.boot_at)
        await asyncio.sleep(self.init_seconds)
        if self.real_open:
            p.proc = rc._Process()
            p.proc.started = asyncio.get_running_loop().time()
        else:
            rc.expect_store()  # as ``_post_startup`` does: the store's open begins before the consumers and the drain
        container = MagicMock()
        container.logger = MagicMock(return_value=LOG)
        container.connectors_map = {}
        container.resume_takeover_tasks = set()
        p.container = container
        g = self._graph_shared()
        if self.real_open:
            from app.connectors_main import _sweep_stale_state

            rc._PROCESS_VAR.set(p.proc)
            await _sweep_stale_state(container, g, LOG)  # the real start-up step: opens the store's attempt chain, then sweeps (or defers)
        p.phase_b = await _start_services_after_resume(container, g, SimpleNamespace(graph_provider=g), LOG)
        p.returned_at = asyncio.get_running_loop().time() - p.started_at - p.boot_at

    def _graph_shared(self) -> Any:  # noqa: ANN401
        if not hasattr(self, "_g"):
            self._g = self._graph()
        return self._g

    def start(self) -> None:
        self.make_rows()
        loop = asyncio.get_running_loop()
        for p in self.pods:
            def go(i: int = p.index) -> Any:  # noqa: ANN401
                async def runner() -> None:
                    await self.boot_pod(i)

                return runner()

            ctx = contextvars.copy_context()
            ctx.run(_POD.set, p.index)
            p.boot_task = loop.create_task(go(), context=ctx)
            p.tasks.append(p.boot_task)

    def crash(self, i: int) -> None:
        p = self.pods[i]
        p.crashed = True
        db = getattr(p.store, "_db", None)
        if db is not None:
            db.dead = True  # a kill gives nothing back: whatever the cancelled tasks try next finds the connection gone
        for t in list(p.tasks):
            t.cancel()
        for t in list(getattr(p.container, "resume_takeover_tasks", []) or []):
            t.cancel()

    async def shutdown(self, i: int) -> None:
        """A graceful stop of pod ``i``, in the order of ``shutdown_container_resources``: the resume tasks and waiters are cancelled and
        joined, then the claim gives each licence back with one bounded attempt and closes the store. Its consumers stop."""
        p = self.pods[i]
        # (as in the product: only the set of resume tasks; the claim's own finishers and heartbeats are cancelled by ``claim.close``)
        tasks = [t for t in list(getattr(p.container, "resume_takeover_tasks", [])) if t is not asyncio.current_task()]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        claim = getattr(p.container, "resume_claim", None)
        if claim is not None:
            await asyncio.wait_for(claim.close(), 30)
        p.crashed = True

    def freeze(self, i: int, seconds: float) -> None:
        self.pods[i].frozen_until = asyncio.get_running_loop().time() + seconds

    def _all_done(self) -> bool:
        if self.fault_task is not None and not self.fault_task.done():
            return False
        for p in self.pods:
            if p.crashed:
                continue
            if p.boot_task is not None and not p.boot_task.done():
                return False
            for t in getattr(p.container, "resume_takeover_tasks", []) if p.container is not None else []:
                if not t.done() and not t.get_name().startswith("boot_resume_monitor"):
                    return False
        return not any(self.events.values()) and not self.running and not self._busy and not self._pending_redeliveries and not self._pending_handlers

    async def settle(self, limit: float, step: float = 10.0) -> None:
        loop = asyncio.get_running_loop()
        end = loop.time() + limit if not self.virtual else limit
        while loop.time() < end:
            await asyncio.sleep(step)
            if self._all_done():
                return

    def report(self) -> dict:
        dups = collections.Counter()
        for c in self.ids:
            if len(self.runs[c]) > 1:
                if c in self.webhook:
                    dups["webhook"] += 1
                elif c in self.queued:
                    dups["queued"] += 1
                elif c in self.flagged and c in self.no_stamp:
                    dups["always"] += 1
                else:
                    dups["plain"] += 1
        boots = [p.boot_at for p in self.pods if not p.crashed]
        last_boot = max(boots) if boots else 0.0
        return {
            "dup": dups["plain"], "dup_queued": dups["queued"], "dup_always": dups["always"],
            "unstarted": sum(1 for c in self.ids if not self.runs[c]),
            "webhook_missed": sum(1 for c in self.webhook if not any(t >= last_boot for t, _ in self.runs[c])),
            "consumers_up": [(p.consumers_up_at - p.started_at - p.boot_at) if p.consumers_up_at is not None else None for p in self.pods],
            "live_licences": len(self.live_licences),
            "dropped_licences": self.dropped_licences,
            "fenced": self.fenced,
            "returned": [p.returned_at for p in self.pods],
        }

    async def close(self) -> None:
        rc.reset_pod_clock_state()
        for p in self.pods:
            for t in list(p.tasks):
                t.cancel()
            await asyncio.gather(*p.tasks, return_exceptions=True)
            claim = getattr(p.container, "resume_claim", None)
            if claim is not None and not p.crashed:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await asyncio.wait_for(claim.close(), 20)
            elif p.store is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await p.store.close()
        for t in list(self._consumer_tasks):
            t.cancel()
