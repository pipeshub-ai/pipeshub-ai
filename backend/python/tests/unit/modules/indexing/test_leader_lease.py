"""The Redis leader lease shared by the indexing background loops: only the
holder renews it, and a replica that does not hold it leaves it alone."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
from redis.asyncio import Redis

from app.modules.indexing.vector_membership_backfill import (
    VectorMembershipBackfillLeaderLock,
)
from app.services.messaging.config import RedisConfig
from app.services.redis.lease_outcome import LeaseOutcome
from tests.support.log_capture import logged_line
from tests.support.redis_provider_matrix import PROVIDERS

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from tests.support.fake_redis_connection_provider import FakeRedisConnectionProvider

KEY = "test:leader"
TTL = 600


@pytest.fixture(params=PROVIDERS)
def provider(request: pytest.FixtureRequest) -> Iterator[FakeRedisConnectionProvider]:
    make: Callable[[], FakeRedisConnectionProvider] = request.param
    with patch(
        "app.services.redis.connection_provider_factory.get_redis_provider",
        return_value=(fake := make()),
    ):
        yield fake


def _lock(owner: str) -> VectorMembershipBackfillLeaderLock:
    return VectorMembershipBackfillLeaderLock(
        logging.getLogger("test"), RedisConfig(host="localhost", port=6379), owner, ttl_seconds=TTL, key=KEY,
    )


async def _holder(provider: FakeRedisConnectionProvider) -> str | None:
    return await provider.get_client().get(KEY)


async def test_a_replica_that_does_not_hold_the_lease_leaves_it_alone(provider: FakeRedisConnectionProvider) -> None:
    a, b = _lock("a"), _lock("b")
    assert await a.try_acquire()
    assert not await b.try_acquire()
    assert not await b.refresh()
    assert await _holder(provider) == "a"
    assert await a.refresh()
    assert await a.try_acquire()


async def test_replicas_taking_turns_keep_one_leader(provider: FakeRedisConnectionProvider) -> None:
    locks = [_lock(f"r{i}") for i in range(6)]
    won = [[await lock.try_acquire() for lock in locks] for _ in range(5)]
    assert won == [[True] + [False] * 5] * 5
    assert await _holder(provider) == "r0"


async def test_a_lease_that_moved_is_not_taken_back(provider: FakeRedisConnectionProvider) -> None:
    a, b = _lock("a"), _lock("b")
    assert await a.try_acquire()
    await provider.get_client().delete(KEY)  # expired
    assert await b.try_acquire()
    assert not await a.refresh()
    assert not await a.try_acquire()
    assert await _holder(provider) == "b"
    assert await b.refresh()


async def test_the_holder_renews_the_ttl(provider: FakeRedisConnectionProvider) -> None:
    a = _lock("a")
    client = provider.get_client()
    assert await a.try_acquire()
    await client.expire(KEY, 5)
    assert await a.refresh()
    assert await client.ttl(KEY) > TTL - 5
    await client.expire(KEY, 5)
    assert await a.try_acquire()
    assert await client.ttl(KEY) > TTL - 5


async def test_a_refresh_does_not_bring_back_an_expired_lease(provider: FakeRedisConnectionProvider) -> None:
    a, b = _lock("a"), _lock("b")
    assert await a.try_acquire()
    await provider.get_client().delete(KEY)
    assert not await a.refresh()
    assert await _holder(provider) is None
    assert await b.try_acquire()


async def test_a_released_lease_goes_to_the_next_replica(provider: FakeRedisConnectionProvider) -> None:
    a, b = _lock("a"), _lock("b")
    assert await a.try_acquire()
    await b.release()
    assert await _holder(provider) == "a"
    await a.release()
    assert await b.try_acquire()


class _Refusing(Redis):
    """A Redis client every command of which fails with ``error``: a full, never-evicting Redis refusing the lease script."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error
        self.closed = False

    async def execute_command(self, *_args: object, **_options: object) -> object:
        raise self.error

    async def aclose(self, *_args: object, **_kwargs: object) -> None:
        self.closed = True


@pytest.fixture(autouse=True)
def _fresh_memory_cap_log_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.modules.indexing.vector_membership_backfill._memory_cap_logged_at", {})


async def test_a_full_redis_that_refuses_the_lease_script_is_reported_as_memory_capped(caplog: pytest.LogCaptureFixture) -> None:
    from redis.exceptions import OutOfMemoryError

    lock = _lock("a")
    lock._redis = client = _Refusing(OutOfMemoryError("command not allowed when used memory > 'maxmemory'."))  # type: ignore[assignment]
    with caplog.at_level(logging.WARNING):
        assert await lock.acquire() is LeaseOutcome.MEMORY_CAPPED
        assert not await lock.try_acquire()
    assert not client.closed and lock._redis is client  # Redis answered: the connection is fine
    logged_line(caplog.records, logging.WARNING, "memory limit", lock.key)


async def test_any_other_lease_error_is_not_held_and_drops_the_connection() -> None:
    lock = _lock("a")
    lock._redis = client = _Refusing(ConnectionError("reset"))  # type: ignore[assignment]
    assert await lock.acquire() is LeaseOutcome.NOT_HELD
    assert client.closed and lock._redis is None


async def test_a_failed_refresh_or_release_names_its_own_lease(caplog: pytest.LogCaptureFixture) -> None:
    """Many background loops share this lock: the line has to say which one's lease it was."""
    lock = _lock("a")
    lock._redis = _Refusing(ConnectionError("reset"))  # type: ignore[assignment]
    with caplog.at_level(logging.WARNING):
        assert not await lock.refresh()
        logged_line(caplog.records, logging.WARNING, f"Leader lock {KEY} refresh failed", "reset")
        caplog.clear()
        await lock.release()
        logged_line(caplog.records, logging.WARNING, f"Leader lock {KEY} release failed", "reset")


async def test_outcomes_for_a_free_a_held_and_a_taken_lease(provider: FakeRedisConnectionProvider) -> None:
    a, b = _lock("a"), _lock("b")
    assert await a.acquire() is LeaseOutcome.HELD
    assert await a.acquire() is LeaseOutcome.HELD
    assert await b.acquire() is LeaseOutcome.NOT_HELD


async def test_the_out_of_memory_text_before_redis_7_is_also_memory_capped() -> None:
    """Redis 6.2 rewraps an error from a command inside a script as a plain ResponseError."""
    from redis.exceptions import ResponseError

    lock = _lock("a")
    lock._redis = _Refusing(ResponseError(  # type: ignore[assignment]
        "Error running script (call to f_3446): @user_script:7: @user_script: 7: -OOM command not allowed when used memory > 'maxmemory'.",
    ))
    assert await lock.acquire() is LeaseOutcome.MEMORY_CAPPED


async def test_another_response_error_is_not_memory_capped() -> None:
    from redis.exceptions import ResponseError

    lock = _lock("a")
    lock._redis = client = _Refusing(ResponseError("READONLY You can't write against a read only replica."))  # type: ignore[assignment]
    assert await lock.acquire() is LeaseOutcome.NOT_HELD
    assert client.closed


async def test_the_memory_cap_is_logged_once_per_window_per_lease(caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch) -> None:
    from redis.exceptions import OutOfMemoryError

    now = [1000.0]
    monkeypatch.setattr("app.modules.indexing.vector_membership_backfill.time.monotonic", lambda: now[0])
    full = OutOfMemoryError("command not allowed when used memory > 'maxmemory'.")
    a, b = _lock("a"), _lock("b")  # the same lease key, as the tasks of one process
    a._redis = _Refusing(full)  # type: ignore[assignment]
    b._redis = _Refusing(full)  # type: ignore[assignment]
    other = VectorMembershipBackfillLeaderLock(logging.getLogger("test"), RedisConfig(host="h", port=1), "c", key="test:other")
    other._redis = _Refusing(full)  # type: ignore[assignment]

    with caplog.at_level(logging.WARNING):
        for _ in range(5):
            assert await a.acquire() is LeaseOutcome.MEMORY_CAPPED
            assert await b.acquire() is LeaseOutcome.MEMORY_CAPPED
        logged_line(caplog.records, logging.WARNING, "memory limit", "test:leader")  # one line for ten tries
        caplog.clear()
        assert await other.acquire() is LeaseOutcome.MEMORY_CAPPED
        logged_line(caplog.records, logging.WARNING, "memory limit", "test:other")  # another lease key has its own window
        caplog.clear()
        assert await a.acquire() is LeaseOutcome.MEMORY_CAPPED
        assert not caplog.records  # same window: silent
        now[0] += 601
        await a.acquire()
        logged_line(caplog.records, logging.WARNING, "memory limit", "test:leader")


class _PgLease:
    def __init__(self, held: bool) -> None:
        self.held = held

    async def try_acquire(self) -> bool:
        return self.held


async def test_the_postgres_lease_is_held_or_not_held_and_never_memory_capped() -> None:
    for held, expected in ((True, LeaseOutcome.HELD), (False, LeaseOutcome.NOT_HELD)):
        lock = _lock("a")
        lock._pg = _PgLease(held)  # type: ignore[assignment]
        assert await lock.acquire() is expected
        assert await lock.try_acquire() is held


async def test_an_unreachable_redis_is_not_held_not_memory_capped() -> None:
    """The ping fails before the lease script is tried: nothing says Redis is full."""
    from unittest.mock import patch

    down = _Refusing(ConnectionError("refused"))

    class Provider:
        def create_client(self, _options: object) -> Redis:
            return down

    lock = _lock("a")
    with patch("app.services.redis.connection_provider_factory.get_redis_provider", return_value=Provider()):
        assert await lock.acquire() is LeaseOutcome.NOT_HELD
    assert lock._redis is None


def test_a_lease_outcome_has_no_truth_value() -> None:
    """Every member would be truthy, so `if not await lock.acquire()` would run two leaders."""
    for outcome in LeaseOutcome:
        with pytest.raises(TypeError, match="no truth value"):
            bool(outcome)
        with pytest.raises(TypeError):
            if not outcome:
                pass
