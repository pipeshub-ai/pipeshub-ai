"""The signed-URL download writes a large body to the spool as it arrives: no whole-file buffer, the partial
file gone on every failure, a full spool is queue time, and the fallback to memory is decided before any byte."""
from __future__ import annotations

import asyncio
import errno
import os
import tracemalloc
from typing import TYPE_CHECKING

import pytest
from aiohttp import web

from app.services.messaging.consumer_concurrency import RequeueWithoutAttempt
from app.services.messaging.spool_requeue import SpoolFullRequeue
from app.utils import spool as sp
from app.utils.api_call import ResponseTooLargeError
from tests.unit.services.messaging.spool_support import MIB, serve, spool, spool_files  # noqa: F401
from tests.unit.services.messaging.test_record_handler import _make_handler

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

CHUNK = b"x" * MIB


def sized_handler(total: int, *, hits: list[int] | None = None, content_length: bool = True) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    async def handler(request: web.Request) -> web.StreamResponse:
        if hits is not None:
            hits.append(1)
        response = web.StreamResponse()
        if content_length:
            response.content_length = total
        await response.prepare(request)
        left = total
        while left > 0:
            part = CHUNK[: min(left, MIB)]
            await response.write(part)
            left -= len(part)
        await response.write_eof()
        return response

    return handler


async def test_large_body_spools_small_body_stays_bytes(serve, spool) -> None:  # noqa: F811
    serve.add("/big", sized_handler(300 * 1024))
    serve.add("/small", sized_handler(10 * 1024))
    base = await serve.up()
    handler = _make_handler()
    big = await handler._download_from_signed_url(f"{base}/big", "r1", {})
    assert isinstance(big, sp.SpoolHandle) and os.path.getsize(big.path) == 300 * 1024
    assert big.read_bytes() == b"x" * (300 * 1024)
    small = await handler._download_from_signed_url(f"{base}/small", "r1", {})
    assert isinstance(small, bytes) and len(small) == 10 * 1024
    big.release()
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_body_with_no_length_moves_to_the_file_at_the_threshold(serve, spool) -> None:  # noqa: F811
    serve.add("/chunked", sized_handler(200 * 1024, content_length=False))
    base = await serve.up()
    got = await _make_handler()._download_from_signed_url(f"{base}/chunked", "r1", {})
    assert isinstance(got, sp.SpoolHandle) and got.read_bytes() == b"x" * (200 * 1024)
    got.release()


async def test_the_download_holds_no_whole_file_buffer(serve, spool, monkeypatch) -> None:  # noqa: F811
    """48 MiB through the download: its Python-heap peak stays a few chunks, not the file (main: 2x the file)."""
    monkeypatch.setenv("INDEXING_SPOOL_THRESHOLD_BYTES", str(MIB))
    serve.add("/huge", sized_handler(48 * MIB))
    base = await serve.up()
    handler = _make_handler()
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        got = await handler._download_from_signed_url(f"{base}/huge", "r1", {})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert isinstance(got, sp.SpoolHandle) and os.path.getsize(got.path) == 48 * MIB
    assert peak < 16 * MIB, peak
    got.release()


async def test_partial_download_removed_between_retries(serve, spool, monkeypatch) -> None:  # noqa: F811
    """A body cut short is removed before the back-off, each time; the third try completes."""
    attempts: list[int] = []

    async def flaky(request: web.Request) -> web.StreamResponse:
        attempts.append(1)
        response = web.StreamResponse()
        response.content_length = 300 * 1024
        await response.prepare(request)
        await response.write(b"y" * (200 * 1024))
        if len(attempts) < 3:
            request.transport.close()  # a disconnect mid-body
            return response
        await response.write(b"y" * (100 * 1024))
        await response.write_eof()
        return response

    serve.add("/flaky", flaky)
    base = await serve.up()
    seen_at_backoff: list[list[str]] = []
    real_sleep = asyncio.sleep

    async def sleep(delay: float, *a, **k) -> None:
        if delay in (1, 2, 4):  # the download's own back-off; asyncio.sleep is the one module-wide
            seen_at_backoff.append(spool_files(spool))
        await real_sleep(0)

    monkeypatch.setattr("app.services.messaging.kafka.handlers.record.asyncio.sleep", sleep)
    got = await _make_handler()._download_from_signed_url(f"{base}/flaky", "r1", {})
    assert len(attempts) == 3 and seen_at_backoff == [[], []]
    assert isinstance(got, sp.SpoolHandle) and got.read_bytes() == b"y" * (300 * 1024)
    got.release()
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_cap_exceeded_removes_spool(serve, spool) -> None:  # noqa: F811
    """No Content-Length: the cap is crossed mid-download, after the file was opened; the file goes."""
    serve.add("/chunked", sized_handler(500 * 1024, content_length=False))
    serve.add("/sized", sized_handler(500 * 1024))
    base = await serve.up()
    handler = _make_handler()
    with pytest.raises(ResponseTooLargeError):
        await handler._download_from_signed_url(f"{base}/chunked", "r1", {}, max_bytes=100 * 1024)
    assert spool_files(spool) == [] and spool.reserved_bytes == 0
    with pytest.raises(ResponseTooLargeError):
        await handler._download_from_signed_url(f"{base}/sized", "r1", {}, max_bytes=100 * 1024)
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_enospc_requeues_without_attempt(serve, spool, monkeypatch) -> None:  # noqa: F811
    """ENOSPC while the body arrives: queue time with a back-off, no retry of the download, no partial file,
    and the body is never finished in memory."""
    hits: list[int] = []
    serve.add("/big", sized_handler(2 * MIB, hits=hits))
    base = await serve.up()
    written = {"n": 0}
    real_write = os.write

    def full_after_first(fd: int, data: bytes) -> int:
        written["n"] += 1
        if written["n"] > 1:
            raise OSError(errno.ENOSPC, "no space")
        return real_write(fd, data)

    monkeypatch.setattr(sp.os, "write", full_after_first)
    with pytest.raises(SpoolFullRequeue) as raised:
        await _make_handler()._download_from_signed_url(f"{base}/big", "r1", {})
    monkeypatch.undo()
    assert raised.value.delay_s == sp.REQUEUE_DELAY_S and len(hits) == 1
    assert spool_files(spool) == [] and spool.reserved_bytes == 0
    assert sp.spool_fallback_total() == 0


async def test_fallback_per_record_before_any_byte(serve, spool, monkeypatch) -> None:  # noqa: F811
    """A spool file that cannot be opened: the record's body is held in memory, complete, and the counter says so."""
    serve.add("/big", sized_handler(300 * 1024))
    base = await serve.up()

    def cannot_open(self: sp.RecordSpool, size: int | None) -> sp.SpoolHandle:
        raise sp.SpoolUnavailable("wrong owner")

    monkeypatch.setattr(sp.RecordSpool, "open_handle", cannot_open)
    got = await _make_handler()._download_from_signed_url(f"{base}/big", "r1", {})
    assert isinstance(got, bytes) and got == b"x" * (300 * 1024)
    assert sp.spool_fallback_total() == 1 and spool.reserved_bytes == 0
    assert sp.spool_status()["fallbackTotal"] == 1


async def test_spool_unavailable_falls_back(serve, tmp_path, monkeypatch) -> None:  # noqa: F811
    """No usable spool directory (unwritable, or a memory-backed file system): the record completes in memory, one
    warning, and the /health field says why."""
    monkeypatch.setenv("INDEXING_SPOOL_THRESHOLD_BYTES", str(64 * 1024))
    sp.set_record_spool(None)
    sp.reset_counters()
    locked = tmp_path / "locked"
    locked.mkdir()
    locked.chmod(0o500)
    monkeypatch.setenv("INDEXING_SPOOL_DIR", str(locked / "inner"))
    serve.add("/big", sized_handler(300 * 1024))
    base = await serve.up()
    try:
        handler = _make_handler()
        first = await handler._download_from_signed_url(f"{base}/big", "r1", {})
        second = await handler._download_from_signed_url(f"{base}/big", "r2", {})
        assert isinstance(first, bytes) and isinstance(second, bytes) and len(first) == 300 * 1024
        assert sp.spool_fallback_total() == 2
        status = sp.spool_status()
        assert status["enabled"] is False and status["reason"]
    finally:
        locked.chmod(0o700)
        sp.reset_counters()
    # A memory-backed file system is refused the same way.
    monkeypatch.setenv("INDEXING_SPOOL_DIR", str(tmp_path / "mem"))
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 10**13)
    monkeypatch.setattr(sp, "spool_report", lambda _r: {"fstype": "tmpfs", "mount": "/dev/shm"})
    sp.reset_counters()
    assert sp.get_record_spool() is None and "tmpfs" in str(sp.spool_status()["reason"])
    sp.reset_counters()


async def test_budget_full_three_records(serve, spool, tmp_path, monkeypatch) -> None:  # noqa: F811
    """Room for two 300 KiB records: the third is queue time, the two complete, nothing loops or fails, and every
    reservation is back once the handles are released."""
    gate = asyncio.Event()
    both_granted = asyncio.Event()
    granted: list[int] = []
    loop = asyncio.get_running_loop()
    real_reserve = spool.reserve

    def note_granted(_n: int) -> None:
        granted.append(1)
        if len(granted) >= 2:
            both_granted.set()

    def reserve(nbytes: int) -> None:
        real_reserve(nbytes)  # raises when refused: only a granted reservation is recorded
        loop.call_soon_threadsafe(note_granted, nbytes)  # from the worker thread that took it

    monkeypatch.setattr(spool, "reserve", reserve)

    async def held(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        response.content_length = 300 * 1024
        await response.prepare(request)
        await response.write(b"z" * (150 * 1024))
        await gate.wait()
        await response.write(b"z" * (150 * 1024))
        await response.write_eof()
        return response

    serve.add("/held", held)
    base = await serve.up()
    spool._reserved = 0
    spool.budget = 650 * 1024
    handler = _make_handler()
    first = asyncio.create_task(handler._download_from_signed_url(f"{base}/held", "r1", {}))
    second = asyncio.create_task(handler._download_from_signed_url(f"{base}/held", "r2", {}))
    await asyncio.wait_for(both_granted.wait(), 10)  # r3 starts only once two reservations hold the budget
    with pytest.raises(RequeueWithoutAttempt):
        await handler._download_from_signed_url(f"{base}/held", "r3", {})
    gate.set()
    done = [await first, await second]
    assert all(isinstance(h, sp.SpoolHandle) for h in done)
    for h in done:
        h.release()
    assert spool.reserved_bytes == 0 and spool_files(spool) == []


async def test_a_write_still_running_after_release_gives_its_reservation_back_once(spool, monkeypatch) -> None:  # noqa: F811
    """A cancelled ``to_thread`` write keeps running; ``release()`` in the handler's finally must not wait for it,
    and what the thread reserves after that comes back when it ends. Kills: release giving back before the thread
    grew (64 MiB leaked), and closing the fd under the running write."""
    import threading

    handle = spool.open_handle(1024)
    started, go = threading.Event(), threading.Event()
    real_reserve = spool.reserve

    def slow_reserve(n: int) -> None:
        started.set()
        go.wait(5)
        real_reserve(n)

    monkeypatch.setattr(spool, "reserve", slow_reserve)
    task = asyncio.ensure_future(asyncio.to_thread(handle.write, b"x" * 4096))
    assert await asyncio.to_thread(started.wait, 5)
    task.cancel()
    handle.release()                 # never waits for the thread
    assert spool_files(spool) == []
    go.set()
    with pytest.raises((asyncio.CancelledError, sp.SpoolUnavailable)):
        await task
    for _ in range(250):             # the thread ends on its own (it may still be reserving when the task returns)
        if not handle._writing:
            break
        await asyncio.sleep(0.02)
    assert not handle._writing
    assert spool.reserved_bytes == 0   # its finally gave back what it grew after release()
    handle.release()                 # idempotent: nothing is given back twice
    assert spool.reserved_bytes == 0


async def test_a_body_of_unknown_length_goes_to_a_file_at_the_small_mark(spool) -> None:  # noqa: F811
    """No Content-Length and no size: the body is moved to a file once it passes a few MiB, not the threshold,
    and the bytes held so far are handed over without a copy. Kills: waiting for the 16 MiB threshold (a peak of
    twice the threshold over idle)."""
    sink = sp.BodySink(threshold=16 * MIB)
    await sink.begin(None)
    chunk = b"z" * MIB
    for _ in range(sp.UNKNOWN_LENGTH_SPOOL_AT_BYTES // MIB - 1):
        await sink.write(chunk)
    assert sink.handle is None
    await sink.write(chunk)
    assert sink.handle is not None
    for _ in range(3):
        await sink.write(chunk)
    result = sink.finish()
    try:
        assert isinstance(result, sp.SpoolHandle) and result.read_bytes() == chunk * (sp.UNKNOWN_LENGTH_SPOOL_AT_BYTES // MIB + 3)
    finally:
        result.release()


async def test_a_body_with_a_known_small_length_stays_in_memory(spool) -> None:  # noqa: F811
    sink = sp.BodySink(threshold=16 * MIB)
    await sink.begin(8 * MIB)
    for _ in range(8):
        await sink.write(b"k" * MIB)
    assert sink.handle is None and sink.finish() == b"k" * (8 * MIB)


def test_a_full_spool_waits_and_is_never_given_up_on() -> None:
    """Kills: the base RequeueWithoutAttempt (counted toward the delivery backstop, so a busy disk lost the record,
    and it paused the consumer)."""
    assert issubclass(SpoolFullRequeue, RequeueWithoutAttempt)
    assert SpoolFullRequeue.counts_toward_backstop is False and SpoolFullRequeue.pauses_consumer is False


async def test_a_known_length_above_the_whole_budget_falls_back_to_memory(serve, spool) -> None:  # noqa: F811
    """No wait could ever fit it: memory, counted, before any byte. Kills: a requeue that repeats forever."""
    spool.budget = 100 * 1024
    serve.add("/big", sized_handler(300 * 1024))
    base = await serve.up()
    got = await _make_handler()._download_from_signed_url(f"{base}/big", "r1", {})
    assert isinstance(got, bytes) and got == b"x" * (300 * 1024)
    assert sp.spool_fallback_total() == 1 and spool.reserved_bytes == 0 and spool_files(spool) == []


async def test_an_unknown_length_past_the_whole_budget_is_a_terminal_failure_not_a_requeue(serve, spool) -> None:  # noqa: F811
    hits: list[int] = []
    spool.budget = 200 * 1024
    serve.add("/chunked", sized_handler(500 * 1024, hits=hits, content_length=False))
    base = await serve.up()
    with pytest.raises(sp.SpoolBodyTooLarge, match="larger than the spool budget") as raised:
        await _make_handler()._download_from_signed_url(f"{base}/chunked", "r1", {})
    assert not isinstance(raised.value, RequeueWithoutAttempt)
    assert len(hits) == 1  # not retried: the next try would meet the same size
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


@pytest.mark.parametrize("which", ["session", "response"])
async def test_a_cancel_while_the_http_contexts_close_leaves_no_file(serve, spool, monkeypatch, which) -> None:  # noqa: F811
    """The body is complete when the response or session closes. Kills: finish() inside the contexts (the handle was
    taken from the sink, then lost when the exit raised, and nothing owned the file)."""
    import aiohttp

    serve.add("/big", sized_handler(300 * 1024))
    base = await serve.up()
    cls = aiohttp.ClientSession if which == "session" else aiohttp.ClientResponse
    real = cls.__aexit__

    async def exit_then_cancel(self, *args) -> None:
        await real(self, *args)
        raise asyncio.CancelledError

    monkeypatch.setattr(cls, "__aexit__", exit_then_cancel)
    with pytest.raises(asyncio.CancelledError):
        await _make_handler()._download_from_signed_url(f"{base}/big", "r1", {})
    monkeypatch.undo()
    assert spool_files(spool) == [] and spool.reserved_bytes == 0


async def test_a_spool_that_cannot_be_made_for_want_of_room_waits(serve, tmp_path, monkeypatch) -> None:  # noqa: F811
    """A full volume when the run is made is queue time; the body is not kept in memory instead.
    Kills: get_record_spool() answering None (memory) for ENOSPC."""
    import fcntl

    monkeypatch.setenv("INDEXING_SPOOL_THRESHOLD_BYTES", str(64 * 1024))
    monkeypatch.setenv("INDEXING_SPOOL_DIR", str(tmp_path / "full"))
    monkeypatch.setattr(sp, "_free_bytes", lambda _r: 10**13)
    sp.set_record_spool(None)
    sp.reset_counters()
    serve.add("/big", sized_handler(300 * 1024))
    base = await serve.up()

    def full(*_a, **_k) -> None:
        raise OSError(errno.ENOSPC, "no space")

    monkeypatch.setattr(fcntl, "flock", full)
    try:
        for record in ("r1", "r2"):  # the second is inside the retry cooldown
            with pytest.raises(SpoolFullRequeue):
                await _make_handler()._download_from_signed_url(f"{base}/big", record, {})
        assert sp.spool_fallback_total() == 0
    finally:
        sp.reset_counters()
