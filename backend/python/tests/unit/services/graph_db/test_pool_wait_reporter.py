"""The Neo4j client reports how long a call waited for a pooled connection, timed where the pool is asked and nowhere else.

Round trip and event-loop lateness are not pool waits: the controls below run statements that are slow in exactly those ways, with a pool
that answers at once, and expect (almost) nothing reported.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from neo4j import AsyncGraphDatabase

from app.services.graph_db.neo4j.neo4j_client import Neo4jClient
from app.services.graph_db.neo4j.pool_wait import time_pool_acquires
from app.services.resource_governor.feedback import (
    DownstreamFeedback,
    get_default_downstream_feedback,
    set_default_downstream_feedback,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _isolated() -> Iterator[None]:
    set_default_downstream_feedback(DownstreamFeedback())
    yield
    set_default_downstream_feedback(None)


class _Pool:
    """Hands out a connection after ``acquire_delay_s``, as a pool with nothing free does."""

    def __init__(self, acquire_delay_s: float = 0.0, fail: bool = False) -> None:
        self.acquire_delay_s = acquire_delay_s
        self.fail = fail

    async def acquire(self, *_a: object, **_k: object) -> str:
        await asyncio.sleep(self.acquire_delay_s)
        if self.fail:
            raise TimeoutError("pool exhausted")
        return "connection"


def _driver(pool: object) -> MagicMock:
    driver = MagicMock()
    driver._pool = pool
    return driver


def _waits() -> tuple[int, float]:
    seen = get_default_downstream_feedback().snapshot().pool_waits.get("neo4j")
    return (0, 0.0) if seen is None else (seen.count, seen.seconds)


def _attached(pool: _Pool) -> _Pool:
    report = lambda seconds: get_default_downstream_feedback().report_pool_wait("neo4j", seconds)  # noqa: E731
    assert time_pool_acquires(_driver(pool), report)
    return pool


async def test_a_call_that_waited_for_the_pool_reports_that_wait_in_seconds() -> None:
    pool = _attached(_Pool(acquire_delay_s=0.06))
    assert await pool.acquire("read") == "connection"  # the pool still answers as before
    count, seconds = _waits()
    assert count == 1 and seconds == pytest.approx(0.06, abs=0.02)  # seconds, not milliseconds


async def test_round_trip_and_event_loop_lateness_are_not_a_pool_wait() -> None:
    """Negative control as it is in production: the pool answers at once, the statement is slow because of the network (a 60 ms round trip)
    and because the loop is busy (a 40 ms block). Every call still reports, and the total stays far under what either cost."""
    pool = _attached(_Pool(acquire_delay_s=0.0))
    for _ in range(3):
        await pool.acquire("read")
        await asyncio.sleep(0.06)  # the round trip
        time.sleep(0.04)  # the loop, busy with other records' work
    count, seconds = _waits()
    assert count == 3 and seconds < 0.01


async def test_the_total_follows_the_pool_and_not_the_statement() -> None:
    idle, busy = _attached(_Pool(0.0)), _Pool(0.05)
    for _ in range(2):
        await idle.acquire("read")
    quiet = _waits()[1]
    _attached(busy)
    await busy.acquire("read")
    assert _waits()[1] - quiet > 0.04


async def test_a_failed_acquire_reports_nothing_and_still_raises() -> None:
    pool = _attached(_Pool(acquire_delay_s=0.01, fail=True))
    with pytest.raises(TimeoutError):
        await pool.acquire("read")
    assert _waits() == (0, 0.0)  # the exhausted pool is already counted as pool exhaustion


async def test_a_reporter_that_raises_does_not_change_the_pool() -> None:
    pool = _Pool()

    def broken(_seconds: float) -> None:
        raise RuntimeError("reporter down")

    assert time_pool_acquires(_driver(pool), broken)
    assert await pool.acquire("read") == "connection"


async def test_a_driver_without_a_pool_is_a_missing_signal() -> None:
    reported: list[float] = []
    assert time_pool_acquires(object(), reported.append) is False
    assert time_pool_acquires(_driver(object()), reported.append) is False
    assert reported == []


async def test_the_real_driver_has_a_pool_to_time() -> None:
    """Guards a driver upgrade: if the pool moves, this fails here instead of the signal going quietly missing."""
    driver = AsyncGraphDatabase.driver("bolt://127.0.0.1:1", auth=("neo4j", "x"))
    try:
        assert time_pool_acquires(driver, lambda _s: None) is True
    finally:
        await driver.close()


async def test_connecting_the_client_times_the_pool_of_its_driver() -> None:
    pool = _Pool(acquire_delay_s=0.03)
    driver = _driver(pool)
    driver.verify_connectivity = AsyncMock()
    driver.get_server_info = AsyncMock(return_value=MagicMock(agent="Neo4j/5"))
    client = Neo4jClient(uri="bolt://localhost:7687", username="neo4j", password="pw", database="neo4j", logger=logging.getLogger("test.pool_wait"))
    with patch("app.services.graph_db.neo4j.neo4j_client.AsyncGraphDatabase.driver", return_value=driver), \
            patch.object(client, "_ensure_database_exists", AsyncMock(return_value=True)):
        assert await client.connect()
    await driver._pool.acquire("read")
    count, seconds = _waits()
    assert count == 1 and seconds == pytest.approx(0.03, abs=0.02)


async def test_a_pool_wait_is_not_a_governor_symptom() -> None:
    pool = _attached(_Pool(acquire_delay_s=0.03))
    await pool.acquire("read")
    assert get_default_downstream_feedback().drain().is_empty


TESTED_DRIVER_VERSIONS = ((6, 4, 0), (6, 5, 0))  # [low, high): the range the wrapper was checked against


async def test_the_driver_is_inside_the_range_the_pool_wrapper_was_tested_with() -> None:
    """Fails when the driver is upgraded outside the tested range, so the private pool is re-checked before the signal is trusted."""
    import neo4j

    version = tuple(int(x) for x in neo4j.__version__.split(".")[:3])
    assert TESTED_DRIVER_VERSIONS[0] <= version < TESTED_DRIVER_VERSIONS[1], (
        f"neo4j {neo4j.__version__} is outside the tested range; re-check neo4j/pool_wait.py and update this range"
    )


async def test_the_private_pool_has_the_shape_the_wrapper_relies_on() -> None:
    """The driver's pool is `driver._pool` with a coroutine `acquire(access_mode, timeout, database, bookmarks, auth, ...)`."""
    import inspect

    driver = AsyncGraphDatabase.driver("bolt://127.0.0.1:1", auth=("neo4j", "x"))
    try:
        acquire = driver._pool.acquire
        assert inspect.iscoroutinefunction(acquire)
        params = list(inspect.signature(acquire).parameters)
        assert params[:3] == ["access_mode", "timeout", "database"]
        assert time_pool_acquires(driver, lambda _s: None) is True
        assert driver._pool.acquire is not acquire  # wrapped
    finally:
        await driver.close()


async def test_a_pool_that_cannot_be_wrapped_is_a_missing_signal_not_an_error() -> None:
    class Frozen:
        __slots__ = ()

        async def acquire(self) -> None: ...

    assert time_pool_acquires(_driver(Frozen()), lambda _s: None) is False
