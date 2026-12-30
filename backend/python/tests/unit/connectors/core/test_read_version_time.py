"""Every version read goes through one wrapper that never raises: a refusal is "the source keeps none", anything else
that goes wrong is "read again later", and a read never fails the item it belongs to."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest

from app.connectors.core.base.version_time import VersionRead, read_version_time
from app.models.source_dates import VersionTimeState

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

SAVED = 1_780_000_000_000


class _HttpError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}: user alice@example.com not allowed")
        self.status = status


class _ResponseError(Exception):
    def __init__(self, status: int) -> None:
        super().__init__("failed")
        self.response = SimpleNamespace(status_code=status)


def _call(result: object = None, exc: BaseException | None = None) -> Callable[[], Awaitable[object]]:
    async def call() -> object:
        if exc is not None:
            raise exc
        return result
    return call


async def test_a_time_is_a_time() -> None:
    assert await read_version_time(_call(SAVED)) == VersionRead(VersionTimeState.TIME, SAVED)


async def test_no_time_from_the_source_is_none() -> None:
    assert (await read_version_time(_call(None))).state is VersionTimeState.NONE


@pytest.mark.parametrize("value", [0, -5, "2026-05-28", True, 10**16])
async def test_a_value_that_is_no_time_is_pending(value: object) -> None:
    assert (await read_version_time(_call(value))).state is VersionTimeState.PENDING


@pytest.mark.parametrize("error", [_HttpError(401), _HttpError(403), _HttpError(404), _ResponseError(404)])
async def test_a_refusal_is_none(error: Exception) -> None:
    read = await read_version_time(_call(exc=error))
    assert read.state is VersionTimeState.NONE
    assert read.throttled is False


@pytest.mark.parametrize("status", [429, 503])
async def test_a_throttle_is_pending_and_says_so(status: int) -> None:
    for error in (_HttpError(status), _ResponseError(status)):
        read = await read_version_time(_call(exc=error))
        assert read == VersionRead(VersionTimeState.PENDING, None, throttled=True)


@pytest.mark.parametrize(
    "error",
    [_HttpError(500), _HttpError(502), TimeoutError(), asyncio.TimeoutError(), ConnectionError("reset"),
     json.JSONDecodeError("x", "{", 0), KeyError("modifiedTime"), ValueError("bad"), RuntimeError("retries exhausted")],
)
async def test_version_read_failure_is_pending_and_never_raises(error: Exception) -> None:
    read = await read_version_time(_call(exc=error))
    assert read.state is VersionTimeState.PENDING
    assert read.at_ms is None


async def test_a_source_specific_throttle_signal_is_pending() -> None:
    """A source may say "slow down" with a status that elsewhere means refused (a rate-limit 403)."""
    read = await read_version_time(_call(exc=_HttpError(403)), throttled=lambda e: getattr(e, "status", None) == 403)
    assert read == VersionRead(VersionTimeState.PENDING, None, throttled=True)


async def test_a_throttle_predicate_that_raises_is_still_no_raise() -> None:
    def broken(_: BaseException) -> bool:
        raise ValueError("oops")
    assert (await read_version_time(_call(exc=_HttpError(500)), throttled=broken)).state is VersionTimeState.PENDING


async def test_a_cancel_is_not_swallowed() -> None:
    """A stop of the run is not a failed read."""
    with pytest.raises(asyncio.CancelledError):
        await read_version_time(_call(exc=asyncio.CancelledError()))


async def test_the_failure_text_is_not_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    await read_version_time(_call(exc=_HttpError(500)))
    assert "alice@example.com" not in caplog.text


async def test_a_status_accessor_that_raises_is_still_no_raise() -> None:
    class Odd(Exception):
        @property
        def status_code(self) -> int:
            raise RuntimeError("no status")

    assert (await read_version_time(_call(exc=Odd()))).state is VersionTimeState.PENDING


async def test_a_read_that_never_answers_is_pending() -> None:
    async def hangs() -> object:
        await asyncio.Event().wait()

    read = await asyncio.wait_for(read_version_time(hangs, timeout_s=0.05), timeout=5)
    assert read.state is VersionTimeState.PENDING


@pytest.mark.parametrize("seconds", [1_700_000_000, 99_999_999_999])
async def test_a_time_in_seconds_is_no_time(seconds: int) -> None:
    """A vendor value under 10^11 reads as seconds (it would be before 1973 as ms): read again, never taken."""
    assert (await read_version_time(_call(seconds))).state is VersionTimeState.PENDING
