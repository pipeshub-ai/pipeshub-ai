"""Shared harness for the boot resume integration tests, on Redis and on PostgreSQL.

``Pods.boot_stores`` runs ``resume_sync_services`` unmodified in one process per simulated pod, each with its own claim,
connector map and per-connector init lock, over one graph the pods share. The graph returns the connector's current
document from ``get_document``, so the re-read paths (the DONE and ACQUIRED re-reads, the takeover's current intent) run
for real. Only the connector's construction, the sync run and the dispatcher are faked.

``DelayProxy`` is a TCP front for a server that delays every reply, or drops every connection and refuses new ones for a
while (a failover), or swallows everything.

``check_skewed_interruptions`` is the clock-source scenario shared by both stores.
"""
from __future__ import annotations

import asyncio
import contextvars
import copy
import logging
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

if TYPE_CHECKING:
    from collections.abc import Callable

from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.sync.resume_claim import (
    Claim,
    ResumeClaim,
    ResumeClaimStore,
    StartOutcome,
)
from app.connectors.core.sync.sync_coordinator import Admission, SyncLease
from app.connectors_main import resume_sync_services

LOG = logging.getLogger("resume_claim_it")
TAKEOVER_DRAIN_SECONDS = 60.0
_POD: contextvars.ContextVar[int] = contextvars.ContextVar("resume_it_pod", default=-1)


class Pods:
    def __init__(self) -> None:
        self.runs: list[str] = []
        self.notices: list[str] = []
        self.published: list[str] = []  # starts made by takeover waiters (the real dispatcher is not under test)
        self.returned_at = 0.0  # wall time at which the last boot's ``resume_sync_services`` returned
        self.pending_takeovers = 0
        self.finishers_left = 0
        self._progress = asyncio.Event()  # set by every start

    def _record_start(self, connector_id: str) -> None:
        self.runs.append(connector_id)
        self._progress.set()

    async def wait_for_starts(self, count: int) -> None:
        """Returns once ``count`` connectors have started (an event per start, not a poll)."""
        while len(self.runs) < count:
            self._progress.clear()
            await self._progress.wait()

    @property
    def duplicated(self) -> int:
        return len(self.runs) - len(set(self.runs))

    async def _run_sync_task(self, connector: object, connector_id: str, *a: object, **k: object) -> None:
        self._record_start(connector_id)
        await asyncio.sleep(0.05)
        self.notices.append(connector_id)

    async def boot(self, config: object, ids: list[str], processes: int = 1, use_store: bool = True, orgs: int = 1) -> list[dict]:
        """Start ``processes`` connector services at once on a Redis; each opens its store the way a process does."""
        stores = [await ResumeClaimStore.open(LOG, config) if use_store else None for _ in range(processes)]
        assert all(stores) or not use_store, "the test Redis must be reachable"
        return await self.boot_stores(stores, ids, orgs=orgs)

    async def boot_stores(
        self, stores: list[ResumeClaimStore | None], ids: list[str], *, orgs: int = 1, drain_seconds: float = TAKEOVER_DRAIN_SECONDS
    ) -> list[dict]:
        """One service per store, started at once; each gets its own container, claim, connector map and init locks.

        The patches wrap all of them: patching per service would let one's exit restore what another is using.
        A takeover waiter's start (``_publish_startup_resync``) is recorded in ``runs`` like a direct one, so a connector
        started a second time by a waiter is seen. The waiters are given time to end on their own after the boot pass
        returns (``drain_seconds``, 60 s by default): one still polling then fails the test instead of being cancelled unseen.
        They are awaited before the stores are closed: production closes a store only once its last waiter has
        ended (``close_when_idle``), never under a call in flight.
        """
        from app.core.org_context import spawn_detached as real_spawn_detached

        takeovers: list[asyncio.Task] = []

        async def publish_startup_resync(  # noqa: ANN202
            app_container, config_service, logger, *, connector_name, connector_id, org_id, app, graph_provider, before_publish=None
        ):
            if before_publish is not None and not await before_publish():
                return StartOutcome.COVERED
            self._record_start(connector_id)
            self.published.append(connector_id)
            return StartOutcome.STARTED

        def spawn_detached(coro, *, name=None):  # noqa: ANN202
            task = real_spawn_detached(coro, name=name)
            if name and name.startswith("resume_takeover_"):
                takeovers.append(task)
            return task

        docs = {i: {"_key": i, "id": i, "type": "S3", "status": "IDLE"} for i in ids}
        data_store = MagicMock()
        data_store.graph_provider.get_all_orgs = AsyncMock(return_value=[{"_key": f"o{n}"} for n in range(orgs)])

        async def org_apps(org_id: str) -> list[dict]:
            # The connectors are spread over the orgs; a connector belongs to one.
            return [copy.deepcopy(d) for n, d in enumerate(docs.values()) if f"o{n % orgs}" == org_id]

        async def get_document(cid: str, collection: str, raise_on_error: bool = False) -> dict | None:
            d = docs.get(cid)
            return copy.deepcopy(d) if d is not None else None

        async def update_node(cid: str, collection: str, updates: dict) -> bool:
            docs[cid].update(updates)
            return True

        data_store.graph_provider.get_org_apps = org_apps
        data_store.graph_provider.get_document = get_document
        data_store.graph_provider.update_node = update_node
        data_store.graph_provider.get_users = AsyncMock(return_value=[{"id": "u1"}])
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
        containers = []
        for _ in stores:
            container = MagicMock()
            container.logger = MagicMock(return_value=LOG)
            container.connectors_map = {}
            containers.append(container)
        claim_objs = [ResumeClaim(LOG, st) for st in stores]
        claim_of = {id(c): cl for c, cl in zip(containers, claim_objs, strict=True)}
        coordinator = MagicMock()
        coordinator.begin = AsyncMock(return_value=(Admission.GRANTED, SyncLease("c", "t", 1)))

        async def spawn(lease, coro):  # noqa: ANN202
            await coro
            return MagicMock()

        coordinator.spawn = spawn
        coordinator.end = AsyncMock()
        locks: dict[tuple[int, str], asyncio.Lock] = {}

        def init_lock(cid: str) -> asyncio.Lock:
            # The real lock is per process: simulated pods in one process must not share it, or one pod's claim is
            # serialised behind another's initialisation of the same connector (a state the real fleet never has).
            return locks.setdefault((_POD.get(), cid), asyncio.Lock())

        async def one(n: int) -> None:
            _POD.set(n)
            await resume_sync_services(containers[n], data_store)
            self.returned_at = time.time()

        with patch("app.connectors_main.scope_org_resources", AsyncMock(return_value=(config_service, data_store))), patch.object(
            ConnectorFactory, "initialize_connector", AsyncMock(return_value=MagicMock())
        ), patch("app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator), patch(
            "app.connectors.core.factory.connector_factory.run_sync_task", self._run_sync_task
        ), patch("app.connectors_main._make_resume_claim", AsyncMock(side_effect=lambda app_container, *a: claim_of[id(app_container)])), patch(
            "app.connectors_main.sync_executor_enabled", return_value=False
        ), patch("app.connectors_main.spawn_detached", spawn_detached), patch(
            "app.connectors_main._publish_startup_resync", publish_startup_resync
        ), patch("app.connectors_main.connector_init_lock", init_lock):
            await asyncio.gather(*[one(n) for n in range(len(stores))])
            _, pending = await asyncio.wait(takeovers, timeout=drain_seconds) if takeovers else (set(), set())
            self.pending_takeovers = len(pending)
            for task in pending:
                task.cancel()
            await asyncio.gather(*takeovers, return_exceptions=True)
            self.finishers_left = sum([await c.wait_finishers(drain_seconds) for c in claim_objs])
            assert not self.finishers_left, f"{self.finishers_left} finishes were still being asked again {drain_seconds:g} s after the boot pass"
            assert not pending, f"{len(pending)} takeover waiters were still polling {drain_seconds:g} s after the boot pass"
            # A waiter that finished with an error is a failure of the product, not of the harness.
            for task in takeovers:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()
        for st in stores:
            if st is not None:
                await st.close()
        return [c.connectors_map for c in containers]


class DelayProxy:
    """A TCP front for a test server: every reply is held back ``delay`` seconds (a healthy but slow server), or, with
    ``dark``, everything is swallowed (a server that accepts and never answers)."""

    def __init__(self, upstream_host: str, upstream_port: int, delay: float = 0.0, dark: bool = False) -> None:
        self.upstream = (upstream_host, upstream_port)
        self.delay, self.dark = delay, dark
        self._server: asyncio.AbstractServer | None = None
        self._writers: list[asyncio.StreamWriter] = []
        self._refusing_until = 0.0

    def kill(self) -> None:
        """The store dies and stays dead: every connection is dropped and every new one refused."""
        self.failover(1e9)

    def failover(self, down: float) -> None:
        """A failover or a load balancer reset as the client sees it: every open connection is dropped, so calls in
        flight fail together, and new connections are refused for ``down`` seconds."""
        self._refusing_until = time.monotonic() + down
        for w in self._writers:
            w.close()

    async def __aenter__(self) -> int:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        return self._server.sockets[0].getsockname()[1]

    async def __aexit__(self, *_exc: object) -> None:
        assert self._server is not None
        self._server.close()
        for w in self._writers:
            w.close()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if time.monotonic() < self._refusing_until:
            writer.close()
            return
        self._writers.append(writer)
        ur, uw = await asyncio.open_connection(*self.upstream)
        self._writers.append(uw)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, reply: bool) -> None:
            try:
                while data := await src.read(65536):
                    if self.dark:
                        continue
                    if reply and self.delay:
                        await asyncio.sleep(self.delay)
                    dst.write(data)
                    await dst.drain()
            except Exception:
                pass
            finally:
                dst.close()

        await asyncio.gather(pipe(reader, uw, False), pipe(ur, writer, True))


async def check_skewed_interruptions(make_claim: Callable[[], ResumeClaim], connector_id: str, skew_s: int) -> None:
    """Interruptions are stamped by a pod whose clock is ``skew_s`` seconds off the store's, and a marker must order
    correctly against them whatever the skew.

    The clock the claim reads is the interruption it covers (``owed_since_ms``) or, with none, the store's own. A marker
    stamped with the store's time would sit before an interruption stamped by a pod that is ahead (a covered
    interruption read as owed: a duplicate) and after a later one stamped by a pod that is behind (an owed interruption
    read as covered: a stranded connector). Here the first interruption is stamped on the skewed clock, a resume
    covers it, and a second one, 4 s later on the same clock, is owed. The store's clock is the real one: the test
    server runs on this host, so the skew is the pod's alone."""
    pod_now = int(time.time() * 1000) + skew_s * 1000
    first = pod_now - 2000
    later = first + 4000
    a, b = make_claim(), make_claim()
    decision, handle = await a.decide(connector_id, owed_since_ms=first)
    assert decision is Claim.ACQUIRED and handle is not None
    await a.finish(handle, StartOutcome.STARTED)
    covered, _ = await b.decide(connector_id, owed_since_ms=first)
    owed, h = await b.decide(connector_id, owed_since_ms=later)
    if h is not None:
        await b.finish(h, StartOutcome.COVERED)
    assert covered is Claim.DONE, f"an interruption the resume covered is started again (pod clock {skew_s:+d} s)"
    assert owed is Claim.ACQUIRED, f"an interruption recorded after the resume is skipped (pod clock {skew_s:+d} s)"
