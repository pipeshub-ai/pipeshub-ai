"""A restarted connectors process takes back the reconciler's leader lease at once.

Each process used to take a new random owner, and a killed process never releases its lease, so the
restarted one skipped every tick, without a word, until the dead owner's TTL ran out: a delete left
unfinished waited that much longer. Where the owner is a new one (another host, several workers) the
TTL is what it waits, so it is short and the loop renews it.
"""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.connectors.core.sync import sync_coordinator
from app.connectors.core.sync.sync_coordinator import leader_owner_identity
from app.connectors.services import storage_release
from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from tests.support.eventually import until

fakeredis = pytest.importorskip("fakeredis.aioredis")


def _lock_on(redis: object, host: str, monkeypatch: pytest.MonkeyPatch) -> VectorMembershipBackfillLeaderLock:
    monkeypatch.setenv("HOSTNAME", host)
    monkeypatch.delenv("CONNECTOR_SYNC_EXECUTOR_ID", raising=False)
    lock = VectorMembershipBackfillLeaderLock(
        logging.getLogger("test"), MagicMock(), f"storage-release:{leader_owner_identity()}",
        ttl_seconds=storage_release.LEASE_TTL_SECONDS, key=storage_release.LEADER_KEY,
    )
    lock._redis = redis
    return lock


@pytest.mark.asyncio
async def test_a_restarted_process_takes_back_its_own_lease_and_another_host_waits(monkeypatch) -> None:
    monkeypatch.delenv("REDIS_MODE", raising=False)
    redis = fakeredis.FakeRedis(decode_responses=True)

    assert await _lock_on(redis, "host-a", monkeypatch).try_acquire()
    # Killed: nothing released the lease.
    assert await redis.ttl(storage_release.LEADER_KEY) > 0

    assert await _lock_on(redis, "host-a", monkeypatch).try_acquire()  # restarted on the same host: first try
    other = _lock_on(redis, "host-b", monkeypatch)
    assert not await other.try_acquire()

    await redis.delete(storage_release.LEADER_KEY)  # the TTL ran out
    assert await other.try_acquire()


def test_with_several_workers_in_one_container_each_owner_is_its_own(monkeypatch) -> None:
    monkeypatch.setenv("HOSTNAME", "host-a")
    monkeypatch.delenv("CONNECTOR_SYNC_EXECUTOR_ID", raising=False)
    with patch("app.edition_services.max_connector_workers", return_value=2):
        assert leader_owner_identity() == f"host-a:{sync_coordinator.process_identity()}"
    assert leader_owner_identity() == f"host-a:{sync_coordinator.executor_identity()}"


def test_hosts_that_share_an_explicit_executor_id_do_not_share_a_lease(monkeypatch) -> None:
    monkeypatch.setenv("CONNECTOR_SYNC_EXECUTOR_ID", "exec")
    monkeypatch.setenv("HOSTNAME", "host-a")
    on_a = leader_owner_identity()
    monkeypatch.setenv("HOSTNAME", "host-b")

    assert leader_owner_identity() != on_a


@pytest.mark.asyncio
async def test_a_wait_for_the_lease_is_logged_once_not_every_tick() -> None:
    outcomes = iter(["not_leader", "not_leader", "idle", "not_leader"])
    searched: list[bool] = []

    class Reconciler:
        def __init__(self, **_kwargs: object) -> None:
            pass

        async def tick(self, *, search: bool) -> str:
            searched.append(search)
            return next(outcomes)

    sleeps = iter([None, None, None, None, asyncio.CancelledError()])

    async def sleep(_s: float) -> None:
        if (outcome := next(sleeps)) is not None:
            raise outcome

    container = MagicMock()
    logger = container.logger.return_value
    lock = MagicMock(release=AsyncMock(), close=AsyncMock())
    with patch.object(storage_release, "StorageReleaseReconciler", Reconciler), \
         patch.object(storage_release, "VectorMembershipBackfillLeaderLock", return_value=lock), \
         patch.object(storage_release.MessagingUtils, "_get_redis_config", AsyncMock(return_value={})), \
         pytest.raises(asyncio.CancelledError):
        await storage_release.run_storage_release_loop(container, MagicMock(), sleep=sleep)

    waits = [c for c in logger.info.call_args_list if "waits for its leader lease" in c.args[0]]
    assert len(waits) == 2
    assert waits[0].args[1] == storage_release.LEASE_TTL_SECONDS
    # Deletes without an intent are looked for at the first tick that leads, not again right after it.
    assert searched == [True, True, True, False]


class _Loop:
    """The loop on a real lock in a fake Redis, with a round of the caller's choice."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, tick: object, *, ttl: float = 60, renew: float = 0.05) -> None:
        self.redis = fakeredis.FakeRedis(decode_responses=True)
        monkeypatch.delenv("REDIS_MODE", raising=False)
        monkeypatch.setattr(storage_release, "LEASE_TTL_SECONDS", ttl)
        monkeypatch.setattr(storage_release, "RENEW_SECONDS", renew)
        monkeypatch.setattr(storage_release, "send_owed_files", AsyncMock())
        monkeypatch.setattr(storage_release.MessagingUtils, "_get_redis_config", AsyncMock(return_value={}))
        monkeypatch.setattr(VectorMembershipBackfillLeaderLock, "_client", self._client())
        self.renewals, refresh = 0, VectorMembershipBackfillLeaderLock.refresh

        async def counted(lock: VectorMembershipBackfillLeaderLock) -> bool:
            renewed = await refresh(lock)
            self.renewals += 1
            return renewed
        monkeypatch.setattr(VectorMembershipBackfillLeaderLock, "refresh", counted)
        monkeypatch.setattr(storage_release, "StorageReleaseReconciler", lambda *, lock, **_kw: MagicMock(tick=lambda **_k: tick(lock)))

    def _client(self) -> object:
        redis = self.redis

        async def client(lock: VectorMembershipBackfillLeaderLock) -> object:
            lock._redis = redis
            return redis
        return client

    @staticmethod
    def renews() -> bool:
        return any(t.get_name() == "storage-release-lease" for t in asyncio.all_tasks())

    def start(self) -> asyncio.Task:
        async def sleep(seconds: float) -> None:
            await asyncio.sleep(0 if seconds == storage_release.STARTUP_GRACE_SECONDS else 60)
        return asyncio.create_task(storage_release.run_storage_release_loop(MagicMock(), MagicMock(), sleep=sleep))


def test_a_leader_that_died_holds_the_work_up_for_two_minutes_at_most() -> None:
    """The next process looks two minutes after its start: by then the lease of the one that died is over."""
    assert storage_release.LEASE_TTL_SECONDS <= storage_release.STARTUP_GRACE_SECONDS
    assert storage_release.LEASE_TTL_SECONDS >= 3 * storage_release.RENEW_SECONDS      # two lost renewals lose nothing


@pytest.mark.asyncio
async def test_a_round_longer_than_the_lease_keeps_it_and_the_loops_end_gives_it_back(monkeypatch) -> None:
    leads, go_on = asyncio.Event(), asyncio.Event()

    async def tick(lock: VectorMembershipBackfillLeaderLock) -> str:
        assert await lock.try_acquire()
        leads.set()
        await go_on.wait()
        return "idle"
    loop = _Loop(monkeypatch, tick)
    task = loop.start()
    await asyncio.wait_for(leads.wait(), 5)
    owner = await loop.redis.get(storage_release.LEADER_KEY)
    for _ in range(2):      # nearly over, and again: renewed each time
        await loop.redis.pexpire(storage_release.LEADER_KEY, 20_000)

        async def renewed() -> bool:
            return await loop.redis.pttl(storage_release.LEADER_KEY) > 30_000
        assert await until(renewed, timeout=10)
    assert await loop.redis.get(storage_release.LEADER_KEY) == owner
    other = VectorMembershipBackfillLeaderLock(logging.getLogger("test"), MagicMock(), "other", ttl_seconds=60, key=storage_release.LEADER_KEY)
    assert not await other.try_acquire()
    assert loop.renews()

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await other.try_acquire()
    assert not loop.renews()


@pytest.mark.asyncio
async def test_a_process_that_does_not_lead_never_touches_the_leaders_lease(monkeypatch) -> None:
    async def tick(lock: VectorMembershipBackfillLeaderLock) -> str:
        return "idle" if await lock.try_acquire() else "not_leader"
    loop = _Loop(monkeypatch, tick)
    await loop.redis.set(storage_release.LEADER_KEY, "leader", px=600_000)
    task = loop.start()
    assert await until(lambda: loop.renewals >= 2)
    assert await loop.redis.get(storage_release.LEADER_KEY) == "leader"
    assert await loop.redis.pttl(storage_release.LEADER_KEY) > 300_000      # a renewal would set the loop's own 60 s
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
