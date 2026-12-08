"""``parse_pool.submit_dedicated``: a pool of its own for chat decks, on real worker processes.

The shared pool is often one lane wide. A deck held there for seconds would queue every other upload in the process
behind it; in a pool of its own it queues no one, and no one queues it.
"""
from __future__ import annotations

import asyncio
import os
import sys
import uuid
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from app.modules.parsers import parse_pool
from app.modules.parsers.parse_pool import DedicatedPool, ParseWorkerError
from app.services.resource_governor.kinds import ParseKind, lane_charge_bytes
from tests.support.presentation_worker_jobs import (
    hold_until,
    inflate_refused_deck,
    run_out_of_memory,
)

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

pytestmark = pytest.mark.timeout(120)

DECKS = DedicatedPool("test-decks", workers=1)


@pytest.fixture
def pool(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """A shared pool of one lane, as on a small host."""
    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    monkeypatch.delenv("PARSE_LANES", raising=False)
    monkeypatch.delenv("PARSE_ADMISSION", raising=False)
    governor = MagicMock()
    governor.ceilings = SimpleNamespace(heavy=2)
    parse_pool.set_resource_governor(governor)
    try:
        yield
    finally:
        parse_pool.shutdown_parse_pool()
        parse_pool.set_resource_governor(None)


def _release(tmp_path: Path) -> Path:
    return tmp_path / f"release-{uuid.uuid4().hex}"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@pytest.mark.asyncio
async def test_a_dedicated_job_runs_in_a_worker_process(pool: None) -> None:
    pid = await parse_pool.submit_dedicated(DECKS, os.getpid, label="pid")

    assert pid != os.getpid()


@pytest.mark.asyncio
async def test_a_job_held_in_the_dedicated_pool_does_not_hold_up_the_shared_pool(pool: None, tmp_path: Path) -> None:
    release = _release(tmp_path)
    held = asyncio.create_task(parse_pool.submit_dedicated(DECKS, hold_until, str(release), label="deck"))
    try:
        shared_pid = await asyncio.wait_for(
            parse_pool.submit(os.getpid, label="pdf", kind=ParseKind.INSPECT, process_only=True), 60,
        )
        assert not held.done()
    finally:
        release.touch()
    deck_pid = await asyncio.wait_for(held, 30)

    assert shared_pid != deck_pid


@pytest.mark.asyncio
async def test_a_job_held_in_the_shared_pool_does_not_hold_up_a_dedicated_one(pool: None, tmp_path: Path) -> None:
    release = _release(tmp_path)
    held = asyncio.create_task(parse_pool.submit(hold_until, str(release), label="pdf", process_only=True))
    try:
        await asyncio.wait_for(parse_pool.submit_dedicated(DECKS, os.getpid, label="deck"), 60)
        assert not held.done()
    finally:
        release.touch()
    await asyncio.wait_for(held, 30)


@pytest.mark.asyncio
async def test_cancelling_a_dedicated_job_kills_its_worker(pool: None, tmp_path: Path) -> None:
    first = await parse_pool.submit_dedicated(DECKS, os.getpid, label="warm")
    held = asyncio.create_task(parse_pool.submit_dedicated(DECKS, hold_until, str(_release(tmp_path)), 60.0))
    await asyncio.sleep(0.5)

    held.cancel()
    with pytest.raises(asyncio.CancelledError):
        await held

    for _ in range(100):
        if not _alive(first):
            break
        await asyncio.sleep(0.05)
    assert not _alive(first)


@pytest.mark.asyncio
async def test_a_worker_that_ran_out_of_memory_is_not_reused(pool: None) -> None:
    before = await parse_pool.submit_dedicated(DECKS, os.getpid)

    with pytest.raises(MemoryError):
        await parse_pool.submit_dedicated(DECKS, run_out_of_memory)

    after = await parse_pool.submit_dedicated(DECKS, os.getpid)
    assert after != before


@pytest.mark.asyncio
async def test_a_dedicated_job_past_its_timeout_is_stopped(pool: None, tmp_path: Path) -> None:
    with pytest.raises(ParseWorkerError) as error:
        await parse_pool.submit_dedicated(DECKS, hold_until, str(_release(tmp_path)), 60.0, timeout=1.0)

    assert error.value.cause == "timed_out"


@pytest.mark.asyncio
async def test_with_no_worker_processes_a_dedicated_job_never_runs_in_a_thread() -> None:
    parse_pool.set_resource_governor(None)

    with pytest.raises(ParseWorkerError) as error:
        await parse_pool.submit_dedicated(DECKS, os.getpid)

    assert error.value.cause == "no_worker"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["legacy", "lanes", "classes"])
async def test_every_admission_mode_runs_a_deck_in_the_dedicated_pool_at_its_kind_s_charge(
    monkeypatch: pytest.MonkeyPatch, mode: str,
) -> None:
    """``PARSE_LANES=on`` and ``PARSE_ADMISSION=classes`` route ``submit`` elsewhere; a deck still gets its own pool,
    and lane admission reserves the memory its kind is charged."""
    monkeypatch.setenv(parse_pool.WORKERS_ENV, "1")
    monkeypatch.delenv("PARSE_LANES", raising=False)
    monkeypatch.delenv("PARSE_ADMISSION", raising=False)
    if mode == "lanes":
        monkeypatch.setenv("PARSE_LANES", "on")
    elif mode == "classes":
        monkeypatch.setenv("PARSE_ADMISSION", "classes")
    governor = MagicMock()
    governor.ceilings = SimpleNamespace(heavy=2)
    parse_pool.set_resource_governor(governor)
    demands = []

    async def reserve(permit: object, demand: object, deadline_s: float) -> None:
        demands.append(demand)

    try:
        with patch.object(parse_pool, "reserve_or_adopt", side_effect=reserve):
            pid = await parse_pool.submit_dedicated(
                DECKS, os.getpid, label="deck", size=4 * 1024 * 1024, kind=ParseKind.TEXT,
            )
        assert pid != os.getpid()
        assert list(parse_pool._State.dedicated) == [DECKS.name]
        assert parse_pool._State.pool is None
        assert parse_pool._State.interactive_pool is None
        [demand] = demands
        assert demand.mem_bytes == lane_charge_bytes(ParseKind.TEXT, 4 * 1024 * 1024)
    finally:
        parse_pool.shutdown_parse_pool()
        parse_pool.set_resource_governor(None)


@pytest.mark.asyncio
async def test_shutdown_stops_the_dedicated_workers(pool: None) -> None:
    pid = await parse_pool.submit_dedicated(DECKS, os.getpid)

    assert parse_pool.shutdown_parse_pool() is True

    assert parse_pool._State.dedicated == {}
    for _ in range(100):
        if not _alive(pid):
            break
        await asyncio.sleep(0.05)
    assert not _alive(pid)


@pytest.mark.asyncio
async def test_a_deck_refused_as_too_heavy_leaves_its_worker_ready_for_the_next_deck(pool: None) -> None:
    import io
    import zipfile

    from app.modules.parsers.pptx.chat_presentation import (
        PresentationRefused,
        presentation_to_blocks,
    )
    from app.services.chat_attachments.presentations import CAPS
    from tests.support import presentation_decks as decks

    deck = decks.picture_deck([decks.png()])
    with zipfile.ZipFile(io.BytesIO(deck)) as archive:
        media = next(name for name in archive.namelist() if name.startswith("ppt/media/"))
    hostile = decks.rewrite_members(deck, {media: decks.declared_png(20_000, 20_000)})

    with pytest.raises(PresentationRefused) as refused:
        await parse_pool.submit_dedicated(DECKS, presentation_to_blocks, hostile, CAPS)
    assert refused.value.reason == "too_heavy"

    container = await parse_pool.submit_dedicated(DECKS, presentation_to_blocks, deck, CAPS)
    assert container.blocks[0].data == "Slide 1: Picture slide 1"


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_DATA is enforced on Linux only")
async def test_a_deck_past_its_memory_limit_fails_alone_on_a_fresh_worker(pool: None) -> None:
    import dataclasses

    from app.modules.parsers.pptx.chat_presentation import presentation_to_blocks
    from app.services.chat_attachments.presentations import CAPS
    from tests.support import presentation_decks as decks

    before = await parse_pool.submit_dedicated(DECKS, os.getpid)
    tight = dataclasses.replace(CAPS, memory_limit_bytes=1024 * 1024)

    with pytest.raises(MemoryError):
        await parse_pool.submit_dedicated(DECKS, presentation_to_blocks, decks.text_deck(150), tight)

    assert await parse_pool.submit_dedicated(DECKS, os.getpid) != before
    container = await parse_pool.submit_dedicated(DECKS, presentation_to_blocks, decks.text_deck(2), CAPS)
    assert container.blocks[0].data == "Slide 1: Title 1"


@pytest.mark.asyncio
async def test_a_deck_whose_inflate_its_memory_limit_refused_fails_alone_on_a_fresh_worker(pool: None) -> None:
    """The limit can land inside zlib, which reports it as a damaged stream: still the limit, so the worker goes."""
    from app.services.chat_attachments.presentations import CAPS
    from tests.support import presentation_decks as decks

    before = await parse_pool.submit_dedicated(DECKS, os.getpid)

    with pytest.raises(MemoryError):
        await parse_pool.submit_dedicated(DECKS, inflate_refused_deck, decks.text_deck(2), CAPS)

    assert await parse_pool.submit_dedicated(DECKS, os.getpid) != before


def test_a_pool_whose_second_lane_cannot_start_stops_the_lanes_that_did() -> None:
    import threading

    started: list[threading.Thread] = []
    real_start = threading.Thread.start

    def start(self: threading.Thread) -> None:
        if self.name.startswith("parse-pool-") and started:
            raise RuntimeError("can't start new thread")
        real_start(self)
        if self.name.startswith("parse-pool-"):
            started.append(self)

    with patch.object(threading.Thread, "start", start), pytest.raises(RuntimeError):
        parse_pool._ParsePool(2)

    [first] = started
    first.join(timeout=5)
    assert not first.is_alive()


@pytest.mark.asyncio
async def test_a_permit_is_released_when_the_pool_cannot_be_built(
    pool: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    released: list[int] = []
    permit = SimpleNamespace(release=lambda: released.append(1))

    async def reserve(*_a: object, **_k: object) -> object:
        return permit

    def cannot_start(_workers: int) -> None:
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(parse_pool, "reserve_or_adopt", reserve)
    monkeypatch.setattr(parse_pool, "_ParsePool", cannot_start)

    with pytest.raises(RuntimeError):
        await parse_pool.submit_dedicated(DedicatedPool("never-built", workers=1), os.getpid)

    assert released == [1]
