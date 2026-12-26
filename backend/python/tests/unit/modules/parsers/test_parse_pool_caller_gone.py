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


@pytest.mark.asyncio
async def test_a_job_whose_caller_waits_is_never_told_so(no_workers: None) -> None:
    assert await parse_pool.submit(parse_pool.caller_gone) is False
    assert parse_pool.caller_gone() is False
