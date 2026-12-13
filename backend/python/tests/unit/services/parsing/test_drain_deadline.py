"""``until_drain_deadline`` on the loop's own clock: when a parse cut at the drain deadline is answered, and what
happens to its clean-up and to a request that is itself cancelled."""
from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING

import pytest
from fastapi.responses import JSONResponse

from app.services.parsing.drain import (
    CANCEL_CLEANUP_WAIT_S,
    DrainNotice,
    join_unwinding_parses,
    reset_drain_notice,
    until_drain_deadline,
)
from tests.support.loop_clock import virtual_loop_time
from tests.support.settle import settle

if TYPE_CHECKING:
    from collections.abc import Iterator

    from app.services.parsing.drain import DrainNotice

ANSWER_S = 10.0


@pytest.fixture
def notice(monkeypatch: pytest.MonkeyPatch) -> Iterator[DrainNotice]:
    monkeypatch.setenv("PARSING_DRAIN_ANSWER_SECONDS", str(ANSWER_S))
    yield reset_drain_notice()
    reset_drain_notice()


class _Parse:
    """A parse that runs until cancelled, then takes as long as the test lets its clean-up take."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cleanup_started = asyncio.Event()
        self.release_cleanup = asyncio.Event()
        self.cleaned = asyncio.Event()

    async def run(self) -> JSONResponse:
        self.started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            # The paid-output manifest flush of a cancelled parse, here one that stalls on the store.
            self.cleanup_started.set()
            await self.release_cleanup.wait()
            self.cleaned.set()
            raise
        return JSONResponse({"success": True})


@pytest.mark.asyncio
async def test_a_cut_parse_whose_clean_up_stalls_is_still_answered(
    monkeypatch: pytest.MonkeyPatch, notice: DrainNotice
) -> None:
    virtual_loop_time(monkeypatch)
    loop = asyncio.get_running_loop()
    parse = _Parse()
    answer = asyncio.ensure_future(until_drain_deadline(parse.run()))
    await settle(parse.started.wait())
    begun = loop.time()
    notice.set()

    response = await settle(answer)

    assert response.status_code == 503
    assert response.headers["X-Parsing-Draining"] == "1"
    elapsed = loop.time() - begun
    assert ANSWER_S - 0.5 <= elapsed <= ANSWER_S + CANCEL_CLEANUP_WAIT_S + 0.5
    # Answered while the clean-up was still running; it carries on after the answer and finishes.
    assert not parse.cleaned.is_set()
    parse.release_cleanup.set()
    await settle(parse.cleaned.wait())


@pytest.mark.asyncio
async def test_a_cut_parse_whose_clean_up_is_quick_is_answered_once_it_is_done(
    monkeypatch: pytest.MonkeyPatch, notice: DrainNotice
) -> None:
    virtual_loop_time(monkeypatch)
    parse = _Parse()
    parse.release_cleanup.set()
    answer = asyncio.ensure_future(until_drain_deadline(parse.run()))
    await settle(parse.started.wait())
    notice.set()

    response = await settle(answer)

    assert response.status_code == 503
    assert parse.cleaned.is_set()


@pytest.mark.asyncio
async def test_a_cancelled_request_takes_its_parse_and_waits_for_the_clean_up(notice: DrainNotice) -> None:
    parse = _Parse()
    request = asyncio.ensure_future(until_drain_deadline(parse.run()))
    await settle(parse.started.wait())
    request.cancel()
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    # The request is held until its parse has unwound.
    assert not request.done()
    parse.release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await settle(request)
    assert parse.cleaned.is_set()
    assert not notice.is_set


@pytest.mark.asyncio
async def test_a_parse_error_reaches_the_caller_unchanged(notice: DrainNotice) -> None:
    async def failing() -> JSONResponse:
        raise ValueError("bad file")

    with pytest.raises(ValueError, match="bad file"):
        await settle(until_drain_deadline(failing()))


@pytest.mark.asyncio
async def test_a_parse_that_finishes_after_the_stop_but_before_the_deadline_gets_its_answer(
    notice: DrainNotice,
) -> None:
    proceed = asyncio.Event()
    started = asyncio.Event()

    async def parse() -> JSONResponse:
        started.set()
        await proceed.wait()
        return JSONResponse({"success": True})

    answer = asyncio.ensure_future(until_drain_deadline(parse()))
    await settle(started.wait())
    notice.set()
    await asyncio.sleep(0)
    proceed.set()
    assert (await settle(answer)).status_code == 200


def test_a_waiter_on_another_event_loop_is_woken_too() -> None:
    # Kills: waiting on an event created in the first loop that waited, which fails in any later loop (a loop per test).
    notice = DrainNotice()

    async def wait_and_give_up() -> None:
        waiter = asyncio.ensure_future(notice.wait())
        await asyncio.sleep(0)  # parked in this loop
        waiter.cancel()

    async def wait_then_set() -> bool:
        waiter = asyncio.ensure_future(notice.wait())
        await asyncio.sleep(0)
        notice.set()
        await asyncio.wait_for(waiter, 5)
        return notice.is_set

    asyncio.run(wait_and_give_up())  # the first loop waits and goes away, the stop not begun
    assert asyncio.run(wait_then_set())  # a second loop waits on the same notice and is woken


@pytest.mark.asyncio
async def test_a_request_cancelled_while_the_deadline_clean_up_runs_does_not_cut_it_short(
    monkeypatch: pytest.MonkeyPatch, notice: DrainNotice
) -> None:
    # Kills: a second cancel of the parse, which interrupts the manifest flush the deadline's cancel already started.
    virtual_loop_time(monkeypatch)
    parse = _Parse()
    request = asyncio.ensure_future(until_drain_deadline(parse.run()))
    await settle(parse.started.wait())
    notice.set()
    await settle(parse.cleanup_started.wait())  # the deadline passed: the parse is cancelled and its clean-up has begun
    assert not request.done()
    request.cancel()
    await asyncio.wait({request}, timeout=0)  # the cancel is delivered; the request waits for the clean-up
    assert not request.done()
    parse.release_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await settle(request)
    assert parse.cleaned.is_set()  # the clean-up ran to its end


@pytest.mark.asyncio
async def test_shutdown_waits_for_the_clean_up_of_a_cut_parse(monkeypatch: pytest.MonkeyPatch, notice: DrainNotice) -> None:
    # Kills: a shutdown that closes the stores while a cut parse is still flushing through them.
    virtual_loop_time(monkeypatch)
    parse = _Parse()
    answer = asyncio.ensure_future(until_drain_deadline(parse.run()))
    await settle(parse.started.wait())
    notice.set()
    assert (await settle(answer)).status_code == 503  # answered with the clean-up still running
    assert parse.cleanup_started.is_set()
    joining = asyncio.ensure_future(join_unwinding_parses(60.0))
    _, still_waiting = await asyncio.wait({joining}, timeout=0)
    assert still_waiting  # the shutdown is held while the clean-up runs
    parse.release_cleanup.set()
    await settle(joining)
    assert parse.cleaned.is_set()


@pytest.mark.asyncio
async def test_the_shutdown_wait_is_bounded(monkeypatch: pytest.MonkeyPatch, notice: DrainNotice) -> None:
    virtual_loop_time(monkeypatch)
    parse = _Parse()
    answer = asyncio.ensure_future(until_drain_deadline(parse.run()))
    await settle(parse.started.wait())
    notice.set()
    await settle(answer)
    await settle(join_unwinding_parses(3.0))  # returns although the clean-up is still stalled
    assert not parse.cleaned.is_set()
    parse.release_cleanup.set()
    await settle(parse.cleaned.wait())
