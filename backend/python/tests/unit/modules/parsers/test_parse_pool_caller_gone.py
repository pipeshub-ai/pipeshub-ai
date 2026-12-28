"""A job that runs in a thread learns that its caller was cancelled: the thread itself cannot be stopped."""
from __future__ import annotations

import asyncio
import threading

import pytest

from app.modules.parsers import parse_pool


@pytest.fixture
def no_workers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(parse_pool, "_pool", lambda **_kw: None)


@pytest.mark.asyncio
async def test_a_job_in_a_thread_sees_that_its_caller_was_cancelled(no_workers: None) -> None:
    started, go_on, done = threading.Event(), threading.Event(), threading.Event()
    seen: list[bool] = []

    def job() -> None:
        seen.append(parse_pool.caller_gone())
        started.set()
        go_on.wait(10)
        seen.append(parse_pool.caller_gone())
        done.set()

    task = asyncio.create_task(parse_pool.submit(job))
    assert await asyncio.to_thread(started.wait, 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    go_on.set()
    assert await asyncio.to_thread(done.wait, 10)
    assert seen == [False, True]


def test_a_job_a_lane_runs_itself_for_want_of_a_worker_sees_the_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_worker(_lane: object, _job: object) -> None:
        raise parse_pool._WorkerUnavailable("no fork")

    monkeypatch.setattr(parse_pool._Lane, "_send", no_worker)
    seen: list[bool] = []

    def fn() -> None:
        seen.append(parse_pool.caller_gone())
        job.cancelled.set()
        seen.append(parse_pool.caller_gone())

    job = parse_pool._Job(fn, (), "x", 0)
    parse_pool._Lane(parse_pool._OneShotPool())._run(job)  # type: ignore[arg-type]
    assert seen == [False, True]
    assert parse_pool.caller_gone() is False, "the next job of the lane starts without it"


@pytest.mark.asyncio
async def test_a_job_whose_caller_waits_is_never_told_so(no_workers: None) -> None:
    assert await parse_pool.submit(parse_pool.caller_gone) is False
    assert parse_pool.caller_gone() is False
