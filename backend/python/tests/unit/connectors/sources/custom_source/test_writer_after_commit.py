"""After a commit a push waits for a limited time only, whatever the caches and the broker do."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock

import pytest

from app.connectors.sources.custom_source import writer
from tests.support.loop_clock import virtual_loop_time

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable


class Told:
    """A writer whose steps after a commit are written down, each hanging as long as ``slow`` says."""

    def __init__(self) -> None:
        self.begun, self.ended, self.slow = [], [], {}
        self.writer = writer.Writer.__new__(writer.Writer)
        self.writer._open_people = None
        self.writer._provider = SimpleNamespace(is_write_conflict=lambda _error: False)
        self.writer._processor_of = lambda _org: SimpleNamespace(
            _access_changed=self.step("access"), publish_record_events=self.step("content"))
        self.writer._send_owed = self.step("owed")

    def step(self, name: str) -> Callable[..., Awaitable[None]]:
        async def run(*_: object) -> None:
            self.begun.append(name)
            await asyncio.sleep(self.slow.get(name, 0))
            self.ended.append(name)
        return run

    @staticmethod
    def now() -> float:
        return asyncio.get_running_loop().time()

    async def tell(self, request: writer._Request) -> float:
        tell = writer._Tell()
        tell.events, tell.moved, tell.owed = [(object(), "newRecord")], {"i": "v"}, [("i", "i", {})]
        started = self.now()
        await self.writer._tell("o1", "s1", tell, {}, writer._After(request))
        return self.now() - started


@pytest.fixture
async def told(monkeypatch: pytest.MonkeyPatch) -> Told:
    # What waits here waits on the loop: its clock moves by those waits alone, and the code under test reads it too.
    virtual_loop_time(monkeypatch)
    monkeypatch.setattr(writer, "time", SimpleNamespace(monotonic=asyncio.get_running_loop().time))
    monkeypatch.setattr(writer, "_AFTER_SECONDS", 0.6)
    monkeypatch.setattr(writer, "_CACHE_SECONDS", 0.2)
    return Told()


async def test_access_goes_first_and_new_content_last(told: Told) -> None:
    await told.tell(writer._Request())
    assert told.begun == told.ended == ["access", "owed", "content"]


async def test_content_the_broker_does_not_take_is_cut_off_and_later_groups_do_not_wait_again(
    told: Told, caplog: pytest.LogCaptureFixture,
) -> None:
    told.slow["content"] = 30
    request = writer._Request()
    assert 0.5 < await told.tell(request) < 1.5
    assert told.ended == ["access", "owed"]
    assert await told.tell(request) < 0.2, "a later group of the same push"
    assert told.begun.count("content") == 1 and told.ended == ["access", "owed"] * 2, "access and what is owed are told all the same"
    assert caplog.text.count("1 new texts are left to the sweep") == 2
    assert 0.5 < await told.tell(writer._Request()) < 1.5, "the next push tries again"


async def test_a_drop_of_cached_access_is_waited_for_shortly_and_never_cut_off(told: Told) -> None:
    told.slow["access"] = 1
    request = writer._Request()
    assert 0.15 < await told.tell(request) < 0.6
    assert await told.tell(request) < 0.15, "a later group does not wait, and drops as well"
    assert len(request.dropping) == 2, "the push waits for both before it is answered"
    assert told.ended == ["owed", "content"] * 2
    async with asyncio.timeout(5):
        while told.ended.count("access") < 2:  # noqa: ASYNC110
            await asyncio.sleep(0.01)
    await asyncio.sleep(0)
    assert not writer._DROPPING


async def test_the_time_of_the_answer_ends_the_wait_earlier(told: Told) -> None:
    told.slow["content"] = 30
    assert await told.tell(writer._Request(answer_by=told.now() + 0.1)) < 0.4


async def test_a_push_waits_for_open_drops_until_the_time_of_its_answer(told: Told, caplog: pytest.LogCaptureFixture) -> None:
    told.slow["access"] = 0.5
    context, request = SimpleNamespace(connector_id="s1"), writer._Request(answer_by=told.now() + 5)
    await told.tell(request)
    await told.writer._dropped(context, request)
    assert told.ended.count("access") == 1
    request = writer._Request(answer_by=told.now() + 0.3)
    await told.tell(request)
    await told.writer._dropped(context, request)
    assert told.ended.count("access") == 1
    assert caplog.text.count("still being dropped") == 1, "said once, however many groups there were"


async def test_a_drop_that_is_cancelled_or_fails_late_does_not_fail_the_write(told: Told, caplog: pytest.LogCaptureFixture) -> None:
    async def fails() -> None:
        await asyncio.sleep(0.3)
        raise ConnectionError("gone")

    context, request = SimpleNamespace(connector_id="s1"), writer._Request()
    told.slow["access"] = 30
    await told.tell(request)
    [cancelled] = request.dropping
    cancelled.cancel()
    assert not await writer._After(writer._Request(dropping=request.dropping)).dropped(fails())
    await told.writer._dropped(context, request)
    assert len(request.dropping) == 2
    assert "not dropped (CancelledError)" in caplog.text and "not dropped (ConnectionError)" in caplog.text


async def test_a_step_that_fails_keeps_no_other_from_being_told(told: Told) -> None:
    told.writer._processor_of = lambda _org: SimpleNamespace(
        _access_changed=AsyncMock(side_effect=ConnectionError("gone")),
        publish_record_events=AsyncMock(side_effect=TimeoutError("its own")))
    request = writer._Request()
    await told.tell(request)
    assert told.ended == ["owed"] and not request.late, "a failure is not a wait that ran out"
