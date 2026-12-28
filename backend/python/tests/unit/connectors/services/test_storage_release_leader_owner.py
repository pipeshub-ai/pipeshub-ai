"""A restarted connectors process takes back the reconciler's leader lease at once.

Each process used to take a new random owner, and a killed process never releases its lease, so the
restarted one skipped every tick, without a word, until the dead owner's 30 minute TTL ran out: a
delete left unfinished waited that much longer.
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
