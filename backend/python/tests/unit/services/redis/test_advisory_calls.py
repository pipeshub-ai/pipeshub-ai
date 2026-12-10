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
    now[0] += 29
    with pytest.raises(RedisAdvisoryDown):
        outage.check()
    now[0] += 2
    outage.check()  # the window passed: try again
    outage.failed(ConnectionError("x"))
    assert log.warning.call_count == 2
    outage.ok()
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
