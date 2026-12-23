"""A record event does not wait on a Redis that is down for what only helps it (delete markers, the replay set).

The standard client retries a failed command three times (1 s, 2 s, 4 s) and connects for up to 5 s, so each of these reads
cost an event about 7 s during an outage and left a debug line. They now use a client without retries and with short limits,
remember a failure for a while, and warn once.
"""
from __future__ import annotations

import logging
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.core.org_context import OrgContext, bind
from app.services.messaging.kafka.handlers.record import RecordEventHandler
from app.services.paid_cache import access
from app.services.paid_cache.cache import PaidResultCache
from app.services.redis.advisory import ADVISORY_OPTIONS, Outage, RedisAdvisoryDown
from app.services.redis.config import ClientOptions

PAYLOAD = {"_event_id": "e1", "_delivery_id": "d1"}


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def connect_attempts(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """One entry per attempt to open a connection (the clock is not read: how long a call waits is how many attempts it makes and what each may take)."""
    from redis.asyncio import connection

    attempts: list[int] = []
    real = connection.Connection._connect

    async def counted(self: connection.Connection) -> object:
        attempts.append(1)
        return await real(self)

    monkeypatch.setattr(connection.Connection, "_connect", counted)
    return attempts


def _handler(port: int) -> RecordEventHandler:
    config = AsyncMock()
    config.get_redis_config = AsyncMock(return_value=SimpleNamespace(host="127.0.0.1", port=port))
    event_processor = MagicMock()
    event_processor.graph_provider = AsyncMock()
    return RecordEventHandler(logger=logging.getLogger("advisory-test"), config_service=config,
                              event_processor=event_processor, producer=AsyncMock())


async def test_an_event_does_not_wait_on_a_redis_that_is_down(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, connect_attempts: list[int],
) -> None:
    handler = _handler(_closed_port())
    log = logging.getLogger("advisory-test")
    # The unit conftest gives every handler an in-process cache; this test is about the Redis one a deployment has.
    cache = PaidResultCache(MagicMock(), access._redis_locks(handler.config_service, log), logger=log)
    monkeypatch.setattr(access, "paid_cache_for", lambda *_a, **_k: cache)
    caplog.set_level(logging.WARNING)
    with bind(OrgContext("org-1", None, "job", "job:test", "t")):
        guard = await handler._begin_orphan_guard("rec-1", {})
    entries = await handler._replay_entries("rec-1", PAYLOAD)
    with pytest.raises(RedisAdvisoryDown):  # a best-effort write: the caller swallows it, and it did not wait
        await handler._replay_ref(PAYLOAD).remember("rec-1", 1)  # type: ignore[misc]
    await handler.aclose()
    assert guard is not None
    assert entries is None
    # No retry and no second try inside the window: the markers and the replay set each dial once, and the write after them dials not at all.
    assert len(connect_attempts) == 2, connect_attempts
    warnings = [r.getMessage() for r in caplog.records if "Redis is not answering" in r.getMessage()]
    assert len(warnings) == 2, warnings  # one for the markers, one for the replay set, not one per call


async def test_the_markers_of_a_down_redis_are_read_at_once_and_warn_once(
    caplog: pytest.LogCaptureFixture, connect_attempts: list[int],
) -> None:
    caplog.set_level(logging.WARNING)
    log = logging.getLogger("advisory-test")
    cache = PaidResultCache(MagicMock(), access._redis_locks(_handler(_closed_port()).config_service, log), logger=log)
    reads = [await cache.read_markers("org-1", f"rec-{i}") for i in range(5)]
    assert reads == [None] * 5  # None: Redis could not be read
    assert len(connect_attempts) == 1, connect_attempts  # five reads, one attempt: the failure is remembered
    assert sum("Redis is not answering" in r.getMessage() for r in caplog.records) == 1


async def test_the_locks_keep_the_standard_client_and_only_the_marker_reads_use_the_advisory_one() -> None:
    created: list[ClientOptions] = []

    def create_client(options: ClientOptions) -> MagicMock:
        created.append(options)
        return MagicMock()

    provider = SimpleNamespace(create_client=create_client, key_namespace="")
    config = AsyncMock()
    config.get_redis_config = AsyncMock(return_value=SimpleNamespace(host="h", port=1))
    with patch("app.services.redis.connection_provider_factory.get_redis_provider", return_value=provider):
        await access._redis_locks_of(config)
    standard, advisory = created
    assert standard.retry_attempts == ClientOptions().retry_attempts == 3
    assert advisory is ADVISORY_OPTIONS
    assert advisory.retry_attempts == 0
    assert advisory.socket_connect_timeout_seconds <= 1.0


def test_a_failure_is_remembered_for_the_window_and_one_success_forgets_it() -> None:
    now = [100.0]
    log = MagicMock()
    outage = Outage(log, "Replay set", window_s=30, clock=lambda: now[0])
    outage.check()  # nothing failed yet
    outage.failed(ConnectionError("x"))
    outage.failed(ConnectionError("x"))
    assert log.warning.call_count == 1
    with pytest.raises(RedisAdvisoryDown):
        outage.check()
    now[0] += 14
    with pytest.raises(RedisAdvisoryDown):
        outage.check()
    now[0] += 17
    outage.check()  # the window passed: try again
    outage.failed(ConnectionError("x"))
    assert log.warning.call_count == 2
    outage.ok()
    outage.check()


def test_only_an_unreachable_redis_opens_the_window() -> None:
    from redis import exceptions as redis_exceptions

    log = MagicMock()
    outage = Outage(log, "Replay set", window_s=30, clock=lambda: 0.0)
    for exc in (redis_exceptions.ResponseError("WRONGTYPE"), ValueError("x"), KeyError("k")):
        outage.failed(exc)
        outage.check()  # one call's own error does not switch the others off
    assert log.warning.call_count == 0

    # a cluster client whose start-up nodes are down wraps the connection error
    try:
        try:
            raise redis_exceptions.ConnectionError("no node")
        except redis_exceptions.ConnectionError as cause:
            raise redis_exceptions.RedisClusterException("Redis Cluster cannot be connected") from cause
    except redis_exceptions.RedisClusterException as wrapped:
        o = Outage(log, "Replay set", window_s=30, clock=lambda: 0.0)
        o.failed(wrapped)
        with pytest.raises(RedisAdvisoryDown):
            o.check()
    unrelated = redis_exceptions.RedisClusterException("bad slot")
    o = Outage(log, "Replay set", window_s=30, clock=lambda: 0.0)
    o.failed(unrelated)
    o.check()
    for exc in (redis_exceptions.ConnectionError("x"), redis_exceptions.TimeoutError("x"), OSError("x"), TimeoutError()):
        o = Outage(log, "Replay set", window_s=30, clock=lambda: 0.0)
        o.failed(exc)
        with pytest.raises(RedisAdvisoryDown):
            o.check()


def test_one_call_is_let_through_halfway_to_find_out_whether_redis_is_back() -> None:
    now = [0.0]
    outage = Outage(MagicMock(), "Replay set", window_s=30, clock=lambda: now[0])
    outage.failed(ConnectionError("x"))
    now[0] = 16.0
    outage.check()  # the probe
    with pytest.raises(RedisAdvisoryDown):
        outage.check()  # the others wait for its answer
    outage.ok()  # the probe worked: everything runs again
    outage.check()
    outage.check()


async def test_calls_skipped_inside_the_window_add_no_warning(caplog: pytest.LogCaptureFixture, connect_attempts: list[int]) -> None:
    handler = _handler(_closed_port())
    caplog.set_level(logging.WARNING)
    for i in range(5):
        assert await handler._replay_entries(f"rec-{i}", PAYLOAD) is None
        await handler._forget_replay_set(f"rec-{i}")
        with pytest.raises(RedisAdvisoryDown):
            await handler._replay_ref(PAYLOAD).remember(f"rec-{i}", 1)  # type: ignore[misc]
    await handler.aclose()
    assert len(connect_attempts) == 1, connect_attempts
    messages = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    # The one failure that was tried: the outage's warning and the caller's own line. The 14 calls after it say nothing.
    assert len(messages) == 2, messages


async def test_building_the_advisory_client_is_bounded_and_its_failure_is_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from app.services.messaging.kafka.handlers import record as record_module

    handler = _handler(1)
    calls: list[int] = []

    async def never(*_a: object, **_k: object) -> None:
        calls.append(1)
        await asyncio.Event().wait()

    monkeypatch.setattr(record_module, "redis_from_config_service", never)
    monkeypatch.setattr(record_module, "ADVISORY_SETUP_TIMEOUT_SECONDS", 0.01)
    with pytest.raises(asyncio.TimeoutError):
        await handler._advisory_redis()
    with pytest.raises(RedisAdvisoryDown):  # remembered: no second wait for the configuration store
        await handler._advisory_redis()
    assert len(calls) == 1


def test_a_probe_that_gets_a_command_error_ends_the_window_because_redis_answered() -> None:
    from redis import exceptions as redis_exceptions

    now = [0.0]
    outage = Outage(MagicMock(), "Replay set", window_s=30, clock=lambda: now[0])
    outage.failed(ConnectionError("x"))
    now[0] = 16.0
    outage.check()  # the probe
    outage.failed(redis_exceptions.ResponseError("WRONGTYPE"))  # Redis answered, with a refusal of that one command
    outage.check()
    outage.check()


async def test_a_recovered_set_up_ends_the_window_for_the_other_loops_of_the_service(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.services.redis import advisory

    seen: list[Outage] = []

    class Recording(Outage):
        def __init__(self, *a: object, **k: object) -> None:
            super().__init__(*a, **k)  # type: ignore[arg-type]
            seen.append(self)
            self.oks = 0

        def ok(self) -> None:
            self.oks += 1
            super().ok()

    monkeypatch.setattr(advisory, "Outage", Recording)

    async def build(_config: object) -> object:
        return SimpleNamespace(name="locks")

    monkeypatch.setattr(access, "_redis_locks_of", build)
    backend = access._redis_locks(MagicMock(), logging.getLogger("advisory-test"))
    assert (await backend()).name == "locks"  # type: ignore[attr-defined]
    assert seen[0].oks == 1  # one outage serves every loop of the service: a working set-up clears it for all


async def test_building_the_paid_cache_clients_is_bounded_and_its_failure_is_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    calls: list[int] = []

    async def never(_config: object) -> None:
        calls.append(1)
        await asyncio.Event().wait()

    monkeypatch.setattr(access, "_redis_locks_of", never)
    monkeypatch.setattr("app.services.redis.advisory.ADVISORY_SETUP_TIMEOUT_SECONDS", 0.01)
    backend = access._redis_locks(MagicMock(), logging.getLogger("advisory-test"))
    first, second = await backend(), await backend()
    assert first is second and getattr(first, "degraded", False)  # the in-process locks, both times
    assert len(calls) == 1  # the second call did not wait on the configuration store again
