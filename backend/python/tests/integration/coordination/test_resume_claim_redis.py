"""The boot resume claim on a real Redis: connector-service processes starting at once resume each connector once.

``resume_sync_services`` runs here unmodified, twice at the same time, each with its own claim built from the
configuration service the way a process builds it. Only the graph, the connector's construction and the sync run are
faked; the locks are the production ones over a real server (``REDIS_RUNTIME_TEST_URL``).
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.factory.connector_factory import ConnectorFactory
from app.connectors.core.sync.resume_claim import (
    OWED_ALWAYS,
    Claim,
    ResumeClaim,
    ResumeClaimStore,
    StartOutcome,
)
from app.connectors.core.sync.sync_coordinator import Admission, SyncLease
from app.connectors_main import resume_sync_services
from app.services.messaging.config import RedisConfig
from tests.support.log_capture import assert_event_absent
from tests.support.require_service import missing

pytestmark = [pytest.mark.integration, pytest.mark.timeout(120)]
_LOG = logging.getLogger("resume_claim_it")
TAKEOVER_DRAIN_SECONDS = 60.0


@pytest.fixture(autouse=True)
def _no_resume_left_unqueued(caplog: pytest.LogCaptureFixture):  # noqa: ANN202
    """A resume that failed and could not be queued is a start nobody made: no test may log one."""
    yield
    assert_event_absent(caplog.get_records("call"), "resume_claim.queue_failed_start")  # the test's own phase, not teardown's



@pytest.fixture(params=["REDIS_RUNTIME_TEST_URL", "REDIS_FLOOR_TEST_URL"], ids=["current", "floor-6.2"])
async def redis_config(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch):  # noqa: ANN201
    """The server under test: the one the coordination suite uses, and the oldest supported Redis."""
    var = request.param
    url = os.environ.get(var, "")
    if not url:
        missing(f"{var} is not set")
    host, _, port = url.rpartition(":")
    import redis.asyncio as aioredis

    client = aioredis.Redis(host=host, port=int(port), decode_responses=True)
    try:
        await asyncio.wait_for(client.ping(), timeout=10)
    except Exception as exc:
        await client.aclose()
        missing(f"Redis at {url} does not answer: {exc}")
    monkeypatch.delenv("REDIS_MODE", raising=False)
    monkeypatch.setenv("MESSAGE_BROKER", "redis")
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "2")
    config = RedisConfig(host=host, port=int(port))
    created: list[str] = []
    yield config, client, created
    for key in created:
        await client.delete(key)
    await client.aclose()


@pytest.fixture
def disposable_redis() -> None:
    """The cases that pause every client of the server (``CLIENT PAUSE``) or change its role (``REPLICAOF``) run only on a
    Redis that is the test's own (``COORDINATION_REDIS_DISPOSABLE=1``, as the rest of the coordination suite): on a shared
    server they would stall or demote everyone else's. Missing it fails in CI, never skips."""
    if os.environ.get("COORDINATION_REDIS_DISPOSABLE") != "1":
        missing("COORDINATION_REDIS_DISPOSABLE=1 is not set: this case pauses the server's clients or changes its role")


def _container(config: RedisConfig) -> MagicMock:
    container = MagicMock()
    container.logger = MagicMock(return_value=_LOG)
    container.connectors_map = {}
    container.config_service.return_value.get_redis_config = AsyncMock(return_value=config)
    return container


class _Pods:
    def __init__(self) -> None:
        self.runs: list[str] = []
        self.notices: list[str] = []
        self.published: list[str] = []  # starts made by takeover waiters (the real dispatcher is not under test)
        self.returned_at = 0.0  # wall time at which the last boot's ``resume_sync_services`` returned
        self._progress = asyncio.Event()  # set by every start

    def _record_start(self, connector_id: str) -> None:
        self.runs.append(connector_id)
        self._progress.set()

    async def wait_for_starts(self, count: int) -> None:
        """Returns once ``count`` connectors have started (an event per start, not a poll)."""
        while len(self.runs) < count:
            self._progress.clear()
            await self._progress.wait()

    async def _run_sync_task(self, connector, connector_id, *a, **k) -> None:
        self._record_start(connector_id)
        await asyncio.sleep(0.05)
        self.notices.append(connector_id)

    async def boot(
        self, config: RedisConfig, ids: list[str], processes: int = 1, use_store: bool = True, orgs: int = 1
    ) -> list[dict]:
        """Start ``processes`` connector services at once; each gets its own container, claim and connector map.

        The patches wrap all of them: patching per service would let one's exit restore what another is using.
        A takeover waiter's start (``_publish_startup_resync``) is recorded in ``runs`` like a direct one, so a connector
        started a second time by a waiter is seen. The waiters are given time to end on their own after the boot pass
        returns (``TAKEOVER_DRAIN_SECONDS``): one still polling then fails the test instead of being cancelled unseen.
        They are awaited before the stores are closed: production closes a store only once its last waiter has
        ended (``close_when_idle``), never under a call in flight.
        """
        from app.core.org_context import spawn_detached as real_spawn_detached

        takeovers: list[asyncio.Task] = []

        async def publish_startup_resync(  # noqa: ANN202
            app_container, config_service, logger, *, connector_name, connector_id, org_id, app, graph_provider, before_publish=None
        ):
            from app.connectors.core.sync.resume_claim import StartOutcome as Outcome

            if before_publish is not None and not await before_publish():
                return Outcome.COVERED
            self._record_start(connector_id)
            self.published.append(connector_id)
            return Outcome.STARTED

        def spawn_detached(coro, *, name=None):  # noqa: ANN202
            task = real_spawn_detached(coro, name=name)
            if name and name.startswith("resume_takeover_"):
                takeovers.append(task)
            return task

        apps = [{"_key": i, "type": "S3"} for i in ids]
        data_store = MagicMock()
        data_store.graph_provider.get_all_orgs = AsyncMock(return_value=[{"_key": f"o{n}"} for n in range(orgs)])

        async def org_apps(org_id: str) -> list[dict]:
            # The connectors are spread over the orgs; a connector belongs to one.
            return [a for n, a in enumerate(apps) if f"o{n % orgs}" == org_id]

        data_store.graph_provider.get_org_apps = org_apps
        data_store.graph_provider.get_users = AsyncMock(return_value=[{"id": "u1"}])
        config_service = AsyncMock()
        config_service.get_config = AsyncMock(return_value={"sync": {"selectedStrategy": "SCHEDULED"}})
        containers = [_container(config) for _ in range(processes)]
        stores = [await ResumeClaimStore.open(_LOG, config) if use_store else None for _ in range(processes)]
        assert all(stores) or not use_store, "the test Redis must be reachable"
        claim_objs = [ResumeClaim(_LOG, st) for st in stores]
        claims = iter(claim_objs)
        coordinator = MagicMock()
        coordinator.begin = AsyncMock(return_value=(Admission.GRANTED, SyncLease("c", "t", 1)))

        async def spawn(lease, coro):  # noqa: ANN202
            await coro
            return MagicMock()

        coordinator.spawn = spawn
        coordinator.end = AsyncMock()
        with patch(
            "app.connectors_main.scope_org_resources", AsyncMock(return_value=(config_service, data_store))
        ), patch.object(
            ConnectorFactory, "initialize_connector", AsyncMock(return_value=MagicMock())
        ), patch(
            "app.connectors.core.factory.connector_factory.get_coordinator", return_value=coordinator
        ), patch(
            "app.connectors.core.factory.connector_factory.run_sync_task", self._run_sync_task
        ), patch(
            "app.connectors_main._make_resume_claim", AsyncMock(side_effect=lambda *a: next(claims))
        ), patch("app.connectors_main.sync_executor_enabled", return_value=False), patch(
            "app.connectors_main.spawn_detached", spawn_detached
        ), patch("app.connectors_main._publish_startup_resync", publish_startup_resync):
            await asyncio.gather(*[resume_sync_services(c, data_store) for c in containers])
            self.returned_at = time.time()
            _, pending = await asyncio.wait(takeovers, timeout=TAKEOVER_DRAIN_SECONDS) if takeovers else (set(), set())
            for task in pending:
                task.cancel()
            await asyncio.gather(*takeovers, return_exceptions=True)
            left = sum([await c.wait_finishers(TAKEOVER_DRAIN_SECONDS) for c in claim_objs])
            assert not left, f"{left} finishes were still being asked again {TAKEOVER_DRAIN_SECONDS} s after the boot pass"
            assert not pending, f"{len(pending)} takeover waiters were still polling {TAKEOVER_DRAIN_SECONDS} s after the boot pass"
            # A waiter that finished with an error is a failure of the product, not of the harness.
            for task in takeovers:
                if not task.cancelled() and task.exception() is not None:
                    raise task.exception()
        for st in stores:
            if st is not None:
                await st.close()
        return [c.connectors_map for c in containers]


def _keys(cid: str) -> tuple[str, str]:
    tag = f"pipeshub:resume:{{{cid}}}"
    return f"{tag}:lease", f"{tag}:done"


def _ids(created: list[str], n: int) -> list[str]:
    ids = [f"it-{uuid.uuid4().hex[:8]}" for _ in range(n)]
    for i in ids:
        created.extend(_keys(i))
    return ids


async def _store(config: RedisConfig) -> ResumeClaimStore:
    store = await ResumeClaimStore.open(_LOG, config)
    assert store is not None, "the test Redis must be reachable"
    return store


@pytest.mark.parametrize("run", range(20))
async def test_two_processes_starting_at_once_resume_each_connector_once(redis_config, run: int) -> None:
    """The gate: 20 runs, each with exactly one resume and one notice per connector."""
    config, _, created = redis_config
    ids = _ids(created, 5)
    pods = _Pods()
    map_a, map_b = await pods.boot(config, ids, processes=2)
    assert sorted(pods.runs) == sorted(ids)
    assert sorted(pods.notices) == sorted(ids)
    assert set(map_a) == set(map_b) == set(ids)


async def test_a_non_atomic_claim_resumes_twice(redis_config) -> None:
    """Negative control: the check-then-set claim this replaced, on the same interleaving, resumes twice."""
    config, client, created = redis_config
    (cid,) = _ids(created, 1)
    lease, done = _keys(cid)
    starts = 0
    both_read = asyncio.Event()
    reads = 0
    a_finished = asyncio.Event()

    async def pod(token: str) -> None:
        nonlocal starts, reads
        marker = await client.get(done)
        reads += 1
        if reads == 2:
            both_read.set()
        await both_read.wait()  # each has seen "no marker"; the schedule that broke the first prototype
        if marker is not None:
            return
        if token == "b":
            await a_finished.wait()
        if await client.set(lease, token, nx=True, px=60_000):
            starts += 1
            await client.set(done, "1", px=60_000)
            await client.delete(lease)
        a_finished.set()

    await asyncio.gather(pod("a"), pod("b"))
    assert starts == 2


async def test_the_atomic_claim_resumes_once_in_many_randomised_worlds(redis_config) -> None:
    config, _, created = redis_config
    import random

    rng = random.Random(20261213)
    for _ in range(40):
        (cid,) = _ids(created, 1)
        stores = [await _store(config) for _ in range(rng.randint(2, 6))]
        claims = [ResumeClaim(_LOG, st) for st in stores]
        starts = 0

        async def pod(claim: ResumeClaim, delay: float, cid: str = cid) -> None:
            nonlocal starts
            await asyncio.sleep(delay)
            decision, handle = await claim.decide(cid)
            if decision is Claim.ACQUIRED:
                starts += 1
                await asyncio.sleep(rng.random() * 0.01)
                await claim.finish(handle, StartOutcome.STARTED)

        await asyncio.gather(*[pod(c, rng.random() * 0.02) for c in claims])
        assert starts == 1
        for st in stores:
            await st.close()


async def test_a_process_booting_after_the_first_finished_resumes_nothing(redis_config) -> None:
    config, client, created = redis_config
    ids = _ids(created, 2)
    pods = _Pods()
    await pods.boot(config, ids)
    lease, done = _keys(ids[0])
    assert await client.pttl(done) > 0
    assert await client.exists(lease) == 0
    await pods.boot(config, ids)
    assert sorted(pods.runs) == sorted(ids)


async def test_a_holder_that_dies_mid_resume_lets_the_other_process_resume(redis_config) -> None:
    config, _, created = redis_config
    (cid,) = _ids(created, 1)
    dead, survivor = ResumeClaim(_LOG, await _store(config)), ResumeClaim(_LOG, await _store(config))
    decision, handle = await dead.decide(cid)
    assert decision is Claim.ACQUIRED
    assert (await survivor.decide(cid))[0] is Claim.HELD
    handle.heartbeat.cancel()  # the process is gone: nothing renews, nothing releases
    await asyncio.sleep(3)  # past the 2 s lease
    decision, mine = await survivor.decide(cid)
    assert decision is Claim.ACQUIRED
    await survivor.finish(mine, StartOutcome.STARTED)
    assert (await dead.decide(cid))[0] is Claim.DONE


async def test_a_holder_stalled_past_its_lease_is_fenced(redis_config) -> None:
    """A blocked event loop: its lease lapses, a peer takes the resume, and the stalled pod then wakes up."""
    config, client, created = redis_config
    (cid,) = _ids(created, 1)
    stalled, peer = ResumeClaim(_LOG, await _store(config)), ResumeClaim(_LOG, await _store(config))
    _, old = await stalled.decide(cid)
    old.heartbeat.cancel()  # the loop was blocked: no renewal ran
    await asyncio.sleep(3)
    decision, mine = await peer.decide(cid)
    assert decision is Claim.ACQUIRED
    assert await stalled.still_ours(old) is False  # the fence: it starts nothing
    await stalled.finish(old, StartOutcome.COVERED)  # nothing started, so its late finish writes nothing
    _, done = _keys(cid)
    assert await client.get(done) is None
    await peer.finish(mine, StartOutcome.STARTED)
    assert await client.get(done) is not None


async def test_a_holder_that_started_records_it_while_a_peer_holds_the_lease(redis_config) -> None:
    """The lease lapsed during an outage and a peer took it (to give it back after a wait): the holder's finish lands
    now. It started the connector, so its marker is written, and the peer's lease is left alone; withheld, the peer
    would find no marker when it asks again and start the connector a second time."""
    config, client, created = redis_config
    (cid,) = _ids(created, 1)
    holder, peer = ResumeClaim(_LOG, await _store(config)), ResumeClaim(_LOG, await _store(config))
    _, mine = await holder.decide(cid)
    mine.heartbeat.cancel()
    await asyncio.sleep(3)  # the lease lapses
    decision, theirs = await peer.decide(cid)
    assert decision is Claim.ACQUIRED
    await holder.finish(mine, StartOutcome.STARTED)
    lease, done = _keys(cid)
    assert await client.get(done) is not None, "the start that happened is recorded"
    assert await client.get(lease) is not None, "the peer's lease is not taken from it"
    await peer.finish(theirs, StartOutcome.COVERED)
    assert (await peer.decide(cid))[0] is Claim.DONE


@pytest.mark.parametrize("skew_s", [-40, -5, 0, 5, 40])
async def test_a_pod_clock_off_from_the_graph_writers_never_duplicates_or_strands_a_resume(redis_config, skew_s: int) -> None:
    """Interruptions are stamped by the graph writer's clock, markers by the resume. Compared on two clocks, a skew
    larger than the gap between them flips the order: a pod behind starts a covered interruption again (a duplicate), a
    pod ahead skips an owed one (a stranded connector). The marker is now the interruption it covers, so no pod or store
    clock enters the comparison. The gap is 2 s and the pod's clock is off by ``skew_s`` seconds."""
    from unittest.mock import patch

    config, _, created = redis_config
    (cid,) = _ids(created, 1)
    a, b = ResumeClaim(_LOG, await _store(config)), ResumeClaim(_LOG, await _store(config))
    resume_began = int(time.time() * 1000)
    covered_interrupt = resume_began - 2000  # recorded 2 s before the resume: this resume covers it
    owed_interrupt = resume_began + 2000  # recorded 2 s after it began: owed again
    with patch("app.connectors.core.sync.resume_claim._now_ms", lambda: resume_began + skew_s * 1000):
        _, handle = await a.decide(cid, owed_since_ms=covered_interrupt)
        assert handle is not None
        await a.finish(handle, StartOutcome.STARTED)
    covered, _ = await b.decide(cid, owed_since_ms=covered_interrupt)
    owed, h = await b.decide(cid, owed_since_ms=owed_interrupt)
    if h is not None:
        await b.finish(h, StartOutcome.COVERED)
    assert covered is Claim.DONE, "a covered interruption is not started again"
    assert owed is Claim.ACQUIRED, "an interruption recorded after the resume began is owed"


async def test_a_held_claim_returns_the_marker_it_saw_from_the_server(redis_config) -> None:
    """The snapshot a takeover waiter works from is the claim's own (the Lua script reads the marker in the step that
    answers ``held``), so a holder that finishes just afterwards cannot be taken for an older resume."""
    config, client, created = redis_config
    (cid,) = _ids(created, 1)
    holder, peer = await _store(config), await _store(config)
    assert await holder.claim(cid, "h", OWED_ALWAYS) is Claim.ACQUIRED
    assert await peer.claim(cid, "p1", OWED_ALWAYS) is Claim.HELD
    assert peer.held_marker.pop("p1") == 0, "no marker yet"
    assert await holder.finish(cid, "h", started=True) is True
    lease, done = _keys(cid)
    marker = int(await client.get(done))
    assert await holder.claim(cid, "h2", OWED_ALWAYS) is Claim.ACQUIRED  # a webhook connector is owed again
    assert await peer.claim(cid, "p2", OWED_ALWAYS) is Claim.HELD
    assert peer.held_marker.pop("p2") == marker, "the marker the claim saw, as the server stores it"


async def test_the_heartbeat_keeps_a_slow_start_from_losing_its_lease(redis_config) -> None:
    config, _, created = redis_config
    (cid,) = _ids(created, 1)
    slow, peer = ResumeClaim(_LOG, await _store(config)), ResumeClaim(_LOG, await _store(config))
    decision, handle = await slow.decide(cid)
    assert decision is Claim.ACQUIRED
    await asyncio.sleep(5)  # two and a half lease lifetimes
    assert (await peer.decide(cid))[0] is Claim.HELD
    await slow.finish(handle, StartOutcome.FAILED)


async def test_a_claim_retried_after_a_lost_reply_does_not_wait_on_itself(redis_config) -> None:
    config, client, created = redis_config
    (cid,) = _ids(created, 1)
    store = await _store(config)
    assert await store.claim(cid, "same-token", 0) is Claim.ACQUIRED  # ran, reply lost
    assert await store.claim(cid, "same-token", 0) is Claim.ACQUIRED  # the retry
    assert await store.claim(cid, "other-token", 0) is Claim.HELD


async def test_a_marker_written_for_one_resume_skips_only_what_it_covers(redis_config) -> None:
    config, _, created = redis_config
    (cid,) = _ids(created, 1)
    store = await _store(config)
    assert await store.claim(cid, "t1", 0) is Claim.ACQUIRED
    assert await store.finish(cid, "t1", started=True)
    assert await store.claim(cid, "t2", 0) is Claim.DONE
    assert await store.claim(cid, "t3", 2**62) is Claim.ACQUIRED  # a webhook connector is never skipped
    await store.finish(cid, "t3", started=False)
    assert await store.claim(cid, "t4", 0) is Claim.DONE  # an unstarted finish leaves the marker as it was


async def test_the_marker_is_the_interruption_it_covers_or_the_stores_own_time(redis_config) -> None:
    config, client, created = redis_config
    cid, cid2 = _ids(created, 2)
    store = await _store(config)
    assert await store.claim(cid, "t1", 1_700_000_000_000) is Claim.ACQUIRED
    assert await store.finish(cid, "t1", started=True)
    assert int(await client.get(_keys(cid)[1])) == 1_700_000_000_000
    now = int(time.time() * 1000)
    assert await store.claim(cid2, "t2", 0) is Claim.ACQUIRED  # nothing owed: the store's time
    assert await store.finish(cid2, "t2", started=True)
    assert abs(int(await client.get(_keys(cid2)[1])) - now) < 60_000  # wall-clock-ok: the store's clock is the host's here
    await store.close()


async def test_an_unreachable_store_is_found_in_one_health_check_not_per_connector() -> None:
    started = asyncio.get_running_loop().time()
    assert await ResumeClaimStore.open(_LOG, RedisConfig(host="127.0.0.1", port=1)) is None
    assert asyncio.get_running_loop().time() - started < 5


async def test_boot_with_no_store_resumes_every_connector_without_waiting(redis_config) -> None:
    """The fallback (an unreachable store): every process resumes, quickly."""
    config, _, created = redis_config
    ids = _ids(created, 200)
    pods = _Pods()
    started = asyncio.get_running_loop().time()
    await pods.boot(config, ids, use_store=False)
    assert asyncio.get_running_loop().time() - started < 10
    assert sorted(pods.runs) == sorted(ids)


async def test_a_renew_tells_a_gone_lease_from_one_that_is_ours(redis_config) -> None:
    from app.connectors.core.sync.resume_claim import Renewal

    config, _, created = redis_config
    (cid,) = _ids(created, 1)
    store = await _store(config)
    assert await store.renew(cid, "nobody") is Renewal.GONE
    assert await store.claim(cid, "t1", 0) is Claim.ACQUIRED
    assert await store.renew(cid, "t1") is Renewal.OK
    assert await store.renew(cid, "t2") is Renewal.GONE
    store.tripped = True
    assert await store.renew(cid, "t1") is Renewal.ERROR  # not "gone": a store that cannot answer fences nothing


async def test_a_blocked_event_loop_does_not_trip_a_healthy_store(redis_config) -> None:
    """One connector's blocking init, longer than a call may take: the claims in flight expire together on a healthy server."""
    import time

    config, _, created = redis_config
    ids = _ids(created, 20)
    store = await _store(config)

    async def block() -> None:
        await asyncio.sleep(0.01)
        time.sleep(2.6)  # past the 2 s call timeout

    blocker = asyncio.create_task(block())
    claims = await asyncio.gather(*[store.claim(i, f"t-{i}", 0) for i in ids])
    await blocker
    assert set(claims) == {Claim.ACQUIRED}
    assert not store.tripped
    await store.close()


class _DelayProxy:
    """A TCP front for the test Redis: every reply is held back ``delay`` seconds (a healthy but slow server), or, with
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


@pytest.mark.parametrize("delay", [0.5, 0.8, 1.0, 1.5])
async def test_a_slow_but_healthy_store_still_resumes_each_connector_once(
    redis_config, monkeypatch: pytest.MonkeyPatch, delay: float
) -> None:
    """Slow is not down: three processes booting against a server that answers every command after ``delay`` seconds
    still share the claim. Judging the store dead (a connect handshake takes several round trips) made every process
    resume every connector."""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "60")  # the fixture's 2 s lease is shorter than a slow renew
    ids = _ids(created, 4)
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, delay=delay) as port:
        slow = RedisConfig(host="127.0.0.1", port=port)
        await asyncio.wait_for(pods.boot(slow, ids, processes=3), 100)
    assert sorted(pods.runs) == sorted(ids)
    assert sorted(pods.notices) == sorted(ids)


async def test_a_store_that_never_answers_is_given_up_on_quickly_and_every_connector_still_resumes(redis_config) -> None:
    """The fallback stays bounded: an unreachable store (nothing listening, or listening and silent) is found within
    seconds and the boot resumes as before the claim existed."""
    config, _, _ = redis_config
    log = logging.getLogger("resume_claim_it_down")
    loop = asyncio.get_running_loop()

    async with _DelayProxy(config.host, config.port, dark=True) as port:
        started = loop.time()
        assert await ResumeClaimStore.open(log, RedisConfig(host="127.0.0.1", port=port)) is None
        assert loop.time() - started < 8, "a silent store is found in a few seconds, not one handshake budget"

    free = await asyncio.start_server(lambda *_: None, "127.0.0.1", 0)
    refused = free.sockets[0].getsockname()[1]
    free.close()
    await free.wait_closed()
    started = loop.time()
    assert await ResumeClaimStore.open(log, RedisConfig(host="127.0.0.1", port=refused)) is None
    assert loop.time() - started < 8

    ids = [f"it-{uuid.uuid4().hex[:8]}" for _ in range(3)]
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, dark=True) as port:
        await pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, use_store=False)
    assert sorted(pods.runs) == sorted(ids * 2), "no store: every process resumes every connector, as before"


async def test_many_orgs_on_a_slow_store_finish_the_boot_pass_in_bounded_time(
    redis_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """20 orgs of 3 connectors, every reply 1.9 s late, two processes: orgs are resumed concurrently, so the boot pass
    does not grow with the number of orgs (it took 127 s one org after the other), and each connector starts once."""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "60")
    ids = _ids(created, 60)
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, delay=1.9) as port:
        started = time.time()
        await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=20), 140)
        elapsed = pods.returned_at - started  # the boot pass itself, not the wait for the takeover waiters after it
    assert elapsed < 45, f"the boot pass took {elapsed:.0f} s"
    assert sorted(pods.runs) == sorted(ids), "claimed: one start per connector"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("delay", [0.5, 1.0, 1.9])
async def test_many_connectors_per_pod_on_a_slow_store_do_not_exhaust_the_claim_pool(
    redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, delay: float
) -> None:
    """2 processes x 8 orgs x 30 connectors on a slow store: the claims in flight per process are capped below the
    client's connection pool, so none fails for want of a connection, the breaker stays shut, and each connector
    starts once. (Uncapped, each process held 100 connections for seconds, claims waited past the pool timeout, three
    'No connection available' errors shut the store, and 140 of 240 connectors started twice.)"""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "120")
    ids = _ids(created, 240)
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, delay=delay) as port:
        await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=8), 280)
    assert sorted(pods.runs) == sorted(ids), "one start per connector"
    # Only what was logged while the boot pass ran: the waiters are cancelled after it returns.
    messages = [r.getMessage() for r in caplog.records if r.created <= pods.returned_at]
    assert not [m for m in messages if "No connection available" in m or "are parked for up to" in m], "the store stayed up"


async def test_a_finish_after_the_lease_lapsed_writes_the_marker_unless_a_peer_took_the_lease(redis_config) -> None:
    """A holder whose store was unreachable past its lease still started the resume: when its finish gets through the marker
    is written, so a peer looking later finds it done. If a peer holds the lease, the finish says it is not ours and leaves
    the lease alone; the marker is still written."""
    config, client, created = redis_config
    cid_a, cid_b = _ids(created, 2)
    store = await _store(config)
    assert await store.claim(cid_a, "tok-a", 0) is Claim.ACQUIRED
    await asyncio.sleep(store.lease_seconds + 0.5)  # the lease lapses
    assert await store.finish(cid_a, "tok-a", started=True) is True
    assert await store.claim(cid_a, "tok-peer", 0) is Claim.DONE
    assert await store.finish(cid_a, "tok-a", started=False) is False, "a resume that started nothing writes no marker"

    assert await store.claim(cid_b, "tok-a", 0) is Claim.ACQUIRED
    await asyncio.sleep(store.lease_seconds + 0.5)
    assert await store.claim(cid_b, "tok-peer", 0) is Claim.ACQUIRED  # a peer took the lapsed lease
    assert await store.finish(cid_b, "tok-a", started=True) is False, "the peer's lease is not ours"
    # The resume this holder started is recorded whoever holds the lease now (a marker withheld would let that peer start
    # the connector again); the peer's lease is left alone.
    assert await client.get(_keys(cid_b)[1]) is not None and await client.get(_keys(cid_b)[0]) is not None
    await store.close()


async def test_a_finish_whose_reply_was_lost_is_not_reported_as_a_lost_claim(redis_config, caplog: pytest.LogCaptureFixture) -> None:
    """The finish script ran, its reply was lost, and the retry found its own lease gone: the marker is there, so it is
    success and nothing is logged as a lost claim. With no marker (nothing was started) it is the same; the marker is
    only checked when one should be there."""
    from redis.exceptions import TimeoutError as RedisTimeoutError

    config, client, created = redis_config
    (cid,) = _ids(created, 1)
    store = await _store(config)
    claim = ResumeClaim(_LOG, store)

    def lose_first_reply(script):  # noqa: ANN202
        calls = 0

        async def wrapped(keys, args):  # noqa: ANN202
            nonlocal calls
            calls += 1
            out = await script(keys=keys, args=args)
            if calls == 1:
                raise RedisTimeoutError("reply lost after the script ran")
            return out

        return wrapped

    decision, handle = await claim.decide(cid)
    assert decision is Claim.ACQUIRED
    store._finish_script = lose_first_reply(store._finish_script)
    with caplog.at_level(logging.WARNING, logger=_LOG.name):
        await claim.finish(handle, StartOutcome.STARTED)
    assert not [r for r in caplog.records if "no longer held" in r.getMessage()]
    lease, done = _keys(cid)
    assert await client.get(done) is not None and not await client.exists(lease)
    assert (await store.claim(cid, "someone-else", 0)) is Claim.DONE
    await store.close()


async def test_backpressure_on_a_later_pod_never_restarts_what_a_peer_finished(
    redis_config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pod A resumes and finishes everything; pod B boots after it and about a third of its script calls find no free
    connection (injected where the client runs a script, so the claim's own handling is what is tested). B waits and
    asks again, so nothing A finished is started a second time."""
    import random

    from redis.commands.core import AsyncScript

    config, _, created = redis_config
    ids = _ids(created, 20)
    pods = _Pods()
    await pods.boot(config, ids, processes=1, orgs=4)
    assert sorted(pods.runs) == sorted(ids)

    rng = random.Random(20261215)
    real_call = AsyncScript.__call__

    async def pressured(self, keys=None, args=None, client=None):  # noqa: ANN202
        if rng.random() < 0.3:
            raise ConnectionError("No connection available.")
        return await real_call(self, keys, args, client)

    monkeypatch.setattr(AsyncScript, "__call__", pressured)
    await pods.boot(config, ids, processes=1, orgs=4)
    assert sorted(pods.runs) == sorted(ids), "B started nothing A had finished"


@pytest.mark.timeout(300)
async def test_a_store_that_dies_mid_boot_and_stays_dead_does_not_stall_the_boot(
    redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Retries are for blips; the breaker's trip is the "store is down" signal and ends every retry. With an 8 s lease the
    ride-out is 8 s, so the breaker shuts about 8 s (one ride-out) after the store dies, the connectors that wait are parked for the 10 s grace (30 s in production) and then resume without it. The boot then takes no more than a healthy
    one plus that and a margin, and every connector still starts (the store-down row: a duplicate is possible, never a
    connector left unstarted). Without the trip ending the retries, finish retries and claim re-asks ran on for
    minutes (a 3 x 500 boot took 317 s against 54 s)."""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "8")
    monkeypatch.setattr("app.connectors.core.sync.resume_claim._PARK_GRACE_SECONDS", 10.0)
    healthy_ids, dead_ids = _ids(created, 240), _ids(created, 240)
    async with _DelayProxy(config.host, config.port, delay=0.3) as port:
        healthy = _Pods()
        t0 = time.time()
        await healthy.boot(RedisConfig(host="127.0.0.1", port=port), healthy_ids, processes=3, orgs=8)
        healthy_s = healthy.returned_at - t0
    assert sorted(healthy.runs) == sorted(healthy_ids)
    proxy = _DelayProxy(config.host, config.port, delay=0.3)
    pods = _Pods()
    async with proxy as port:
        async def die() -> None:
            await pods.wait_for_starts(30)  # the boot is under way: some connectors have started
            proxy.kill()

        killer = asyncio.create_task(die())
        t0 = time.time()
        await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), dead_ids, processes=3, orgs=8), 200)
        dead_s = pods.returned_at - t0
        await killer
    print(f"DIES-MID-BOOT healthy={healthy_s:.1f}s dead={dead_s:.1f}s starts={len(pods.runs)}")
    assert set(pods.runs) == set(dead_ids), "every connector started, store or no store"
    assert dead_s <= healthy_s + 8 + 10 + 20, f"boot with a store that died took {dead_s:.0f} s (healthy {healthy_s:.0f} s)"


@pytest.mark.timeout(300)
@pytest.mark.parametrize("outage", [2.0, 5.0, 15.0])
async def test_a_failover_is_ridden_out_and_resumes_nothing_twice(
    redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, outage: float
) -> None:
    """Every connection is reset once while 2 processes boot 8 orgs of 20 connectors on a slow store, and new
    connections are refused for ``outage`` seconds (shorter than the 20 s lease). The calls in flight fail together, which is one event, not three errors in a row:
    each call asks again until the store is back, the breaker stays shut, and no connector is started twice."""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    ids = _ids(created, 160)
    pods = _Pods()
    proxy = _DelayProxy(config.host, config.port, delay=0.5)
    async with proxy as port:
        async def drop() -> None:
            await asyncio.sleep(4)
            proxy.failover(outage)

        dropper = asyncio.create_task(drop())
        await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=8), 250)
        await dropper
    assert sorted(pods.runs) == sorted(ids), "one start per connector across the failover"
    messages = [r.getMessage() for r in caplog.records if r.created <= pods.returned_at]
    assert not [m for m in messages if "are parked for up to" in m], "the breaker stayed shut"


@pytest.mark.timeout(300)
async def test_a_store_that_stops_answering_for_a_few_seconds_is_ridden_out_and_resumes_nothing_twice(
    disposable_redis, redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``CLIENT PAUSE ... ALL`` on the real server: the connections stay up and every command waits, so the calls in
    flight time out (not a refused connection: the ride-out does not apply). A claim that fails this way is asked again
    until the store answers and a finish that fails is asked again with the heartbeat kept; without the first, every
    claim in flight resumes its connector without a claim (a duplicate each), without the second the lease lapses behind
    a connector whose marker was never written and the peer's waiter starts it again."""
    config, client, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    ids = _ids(created, 160)
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, delay=0.5) as port:
        async def pause() -> None:
            await asyncio.sleep(4)
            await client.execute_command("CLIENT", "PAUSE", 5000, "ALL")

        pauser = asyncio.create_task(pause())
        try:
            await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=8), 250)
        finally:
            with contextlib.suppress(asyncio.CancelledError):
                await pauser
    duplicated = len(pods.runs) - len(set(pods.runs))
    assert set(pods.runs) == set(ids) and duplicated == 0, f"{duplicated} connectors started twice"
    messages = [r.getMessage() for r in caplog.records if r.created <= pods.returned_at]
    assert not [m for m in messages if "are parked for up to" in m], "the breaker stayed shut"


@pytest.mark.timeout(300)
async def test_a_primary_that_turns_read_only_for_a_few_seconds_is_ridden_out_and_resumes_nothing_twice(
    disposable_redis, redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """``REPLICAOF`` on the real server: it answers reads and refuses every write with ``READONLY``, as a primary does
    while a failover demotes it. The claim, renew and finish scripts all write, so each fails with a server error on a
    live connection, not a refused one; the calls are asked again until the server is a primary again."""
    config, client, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    ids = _ids(created, 160)
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, delay=0.5) as port:
        async def demote() -> None:
            await asyncio.sleep(4)
            await client.execute_command("REPLICAOF", "127.0.0.1", 1)  # nothing answers there: stays a replica
            await asyncio.sleep(5)
            await client.execute_command("REPLICAOF", "NO", "ONE")

        demoter = asyncio.create_task(demote())
        try:
            await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=8), 250)
        finally:
            await demoter
            await client.execute_command("REPLICAOF", "NO", "ONE")
    duplicated = len(pods.runs) - len(set(pods.runs))
    assert set(pods.runs) == set(ids) and duplicated == 0, f"{duplicated} connectors started twice"


@pytest.mark.timeout(400)
@pytest.mark.parametrize(
    ("leg", "outage", "trigger", "duplicates_allowed"),
    [
        # The legs below take 115 s and 89 s per server: nightly and runnable by name, so the pull request run of the
        # coordination job stays inside its budget. The finish-phase leg and the pause test stay in the pull request run.
        pytest.param("10s-at-35s", 10.0, 35.0, 0, marks=pytest.mark.resume_gate),
        ("finish-phase", 10.0, 60, 0),  # an int: the number of starts that have been made when the store drops
        # Past the 20 s ride-out the breaker shuts the store and the connectors that wait are parked; it answers again
        # within the 30 s grace, so they carry on with the claim: at most the lease-lapse edge starts one twice.
        pytest.param("30s-at-35s", 30.0, 35.0, 2, marks=pytest.mark.resume_gate),
    ],
)
async def test_a_failover_at_the_pace_of_a_slow_store_is_ridden_out(
    redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    leg: str, outage: float, trigger: float, duplicates_allowed: int,
) -> None:
    """The probe's shape: 2 processes x 8 orgs x 40 connectors, every reply 1.9 s late, a 20 s lease, and the store
    drops every connection and refuses new ones for ``outage`` seconds while the boot is under way (at 35 s, or in
    the finish phase: once ``trigger`` connectors have started). The shorter failover test above is too small and
    quick to reach the lease lapse window, where a finish that is not asked again or a claim that is not re-asked
    starts a connector twice. (An outage under the ride-out never reaches those retries, which only serve an error that is not a refused connection: the unit tests of the retry and the re-ask carry that. This test holds the end to end result: one start each, and a boot that ends.)"""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    ids = _ids(created, 320)
    pods = _Pods()
    proxy = _DelayProxy(config.host, config.port, delay=1.9)
    async with proxy as port:
        async def drop() -> None:
            if isinstance(trigger, float):
                await asyncio.sleep(trigger)
            else:
                await pods.wait_for_starts(trigger)
            proxy.failover(outage)

        dropper = asyncio.create_task(drop())
        await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=8), 380)
        await dropper
    assert set(pods.runs) == set(ids), "no connector left unstarted"
    duplicated = len(pods.runs) - len(set(pods.runs))
    assert duplicated <= duplicates_allowed, f"{duplicated} connectors started twice"
    print(f"FAILOVER-LEG {leg} duplicated={duplicated}")


@pytest.mark.timeout(500)
@pytest.mark.resume_gate
async def test_a_lease_shorter_than_the_queue_does_not_lapse_under_a_slow_store(
    redis_config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """2 processes started together x 8 orgs x 80 connectors at 1.9 s per reply with a 20 s lease: renews and finishes
    have a lane of their own and the heartbeat runs until the marker is written, so no lease lapses behind the queue
    of claims. Without that, leases expire while the finishes queue, each process then sees the other's later claim,
    both stand down, and most connectors are started by nobody (590 of 640 on the code before the lane)."""
    config, _, created = redis_config
    monkeypatch.setenv("CONNECTOR_RESUME_LEASE_SECONDS", "20")
    ids = _ids(created, 640)
    pods = _Pods()
    async with _DelayProxy(config.host, config.port, delay=1.9) as port:
        await asyncio.wait_for(pods.boot(RedisConfig(host="127.0.0.1", port=port), ids, processes=2, orgs=8), 480)
    assert sorted(pods.runs) == sorted(ids), "one start per connector, none left unstarted"
    messages = [r.getMessage() for r in caplog.records if r.created <= pods.returned_at]
    assert not [m for m in messages if "no longer held" in m or "taken over" in m], "no lease lapsed"
