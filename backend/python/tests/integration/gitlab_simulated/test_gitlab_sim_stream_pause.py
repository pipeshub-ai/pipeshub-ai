"""A spent API quota holds the indexer's whole queue for the connector, not one record at a time.

Time is the simulator's clock, as in the rest of this suite: the connector's rate-limit waits and this test's holds
advance it, so the 62 s the quota stays spent cost no real time.
"""

import asyncio
import os
import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from fastapi import HTTPException

from app.connectors.core.base.connector.stream_purpose import streaming_for_indexing
from app.connectors.core.base.error.stream_errors import (
    SOURCE_PAUSED_SCOPE_CONNECTOR,
    SOURCE_PAUSED_SCOPE_HEADER,
)

if TYPE_CHECKING:
    from tests.integration.gitlab_simulated.world import World

FILES = int(os.environ.get("GL_PAUSE_FILES", "300"))
WORKERS = 8
# Longer than the 60 s a record may wait for the limit, so a record cannot just ride it out.
QUOTA_SPENT_SECONDS = 62


def _is_file_read(path: str) -> bool:
    return "/repository/files/" in path


async def _index(connector, records, clock, quota_spent_until: float, *, hold_connector: bool) -> dict:
    """The indexing service's queue as it treats a refusal: a 429 puts the record back until its Retry-After and,
    when the answer says the wait holds for the connector, stops asking for every record until then."""
    pending = list(records)
    done: dict[str, bytes] = {}
    ready_at: dict[str, float] = {}
    hold_until = 0.0
    attempts = 0
    during_pause = 0

    async def idle(seconds: float) -> None:
        await asyncio.sleep(0)
        clock.advance(seconds)

    async def worker() -> None:
        nonlocal hold_until, attempts, during_pause
        while True:
            now = clock.t
            if hold_connector and now < hold_until:
                await idle(min(hold_until - now, 1.0))
                continue
            record = next((r for r in pending if ready_at.get(r.id, 0.0) <= now), None)
            if record is None:
                if not pending:
                    return
                await idle(0.2)
                continue
            pending.remove(record)
            attempts += 1
            during_pause += clock.t < quota_spent_until
            try:
                with streaming_for_indexing():
                    response = await connector.stream_record(record)
                    done[record.id] = b"".join([c async for c in response.body_iterator])
            except HTTPException as exc:
                assert exc.status_code == 429, exc.detail
                wait = float(exc.headers["Retry-After"])
                if exc.headers.get(SOURCE_PAUSED_SCOPE_HEADER) == SOURCE_PAUSED_SCOPE_CONNECTOR:
                    hold_until = max(hold_until, clock.t + wait)
                ready_at[record.id] = clock.t + wait
                pending.append(record)

    await asyncio.gather(*(worker() for _ in range(WORKERS)))
    return {"done": done, "attempts": attempts, "during_pause": during_pause}


async def test_pause_holds_queue(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {f"pkg/f{i:04}.py": f"VALUE = {i}\n" for i in range(FILES)})
    await world.sync()
    external_ids = [k for k, d in (await world.by_type("CODE_FILE")).items()
                    if re.fullmatch(r"f\d{4}\.py", str(d.get("recordName", "")))]
    assert len(external_ids) == FILES
    records = [await world.typed(k) for k in external_ids]

    since = len(gl.calls)
    started = gl.clock.t
    gl.quota_spent_until = started + QUOTA_SPENT_SECONDS
    result = await _index(world.connector, records, gl.clock, gl.quota_spent_until, hold_connector=True)

    reads = [c for c in gl.calls[since:] if _is_file_read(c.path)]
    refused = [c for c in reads if c.status == 429]
    assert gl.clock.t - started >= QUOTA_SPENT_SECONDS, "the indexer did not wait out the quota: the scenario did not happen"
    assert refused, "no file read was refused: the scenario did not happen"
    assert len(refused) <= WORKERS, f"{len(refused)} refused reads for {WORKERS} workers"
    # Each stream the indexer starts while the quota is spent holds a worker until the reset (and, on the base build, up
    # to 60 s in the connector): after the first answer the whole queue must be held, so at most one per worker.
    assert result["during_pause"] <= WORKERS, f"{result['during_pause']} streams started during the pause"
    assert len(result["done"]) == FILES                       # nothing lost: every record is indexed after the reset
    assert len(reads) - len(refused) == FILES                 # and read exactly once
    for record in records[:25]:
        assert result["done"][record.id] == f"VALUE = {int(record.file_path[-7:-3])}\n".encode()


# A long window: several Retry-After cycles, as on an instance whose quota is spent for minutes.
LONG_SPENT_SECONDS = 300
LONG_FILES = int(os.environ.get("GL_PAUSE_LONG_FILES", "120"))


def _free_sleep(world: "World") -> Callable[..., Awaitable[None]]:
    """The connector's own waits cost no simulated time, so only the indexer's holds move the clock.

    Without this, every record's wait in the connector adds to the one clock and a build that waits per record
    ends the window by itself after a few streams, which hides the difference this test is for.
    """
    async def sleep(delay: float, *_a, **_k) -> None:
        world.sleeps.append(delay)
        await asyncio.sleep(0)

    return sleep


async def test_a_long_pause_sends_at_most_one_read_per_worker(world, org) -> None:
    gl, p = world.gl, org["project"]
    gl.commit(p, {f"pkg/f{i:04}.py": f"VALUE = {i}\n" for i in range(LONG_FILES)})
    await world.sync()
    keys = [k for k, d in (await world.by_type("CODE_FILE")).items()
            if re.fullmatch(r"f\d{4}\.py", str(d.get("recordName", "")))]
    assert len(keys) == LONG_FILES
    records = [await world.typed(k) for k in keys]
    world.connector.runtime._sleep = _free_sleep(world)

    since = len(gl.calls)
    started = gl.clock.t
    gl.quota_spent_until = started + LONG_SPENT_SECONDS
    result = await _index(world.connector, records, gl.clock, gl.quota_spent_until, hold_connector=True)

    reads = [c for c in gl.calls[since:] if _is_file_read(c.path)]
    refused = [c for c in reads if c.status == 429]
    assert gl.clock.t - started >= LONG_SPENT_SECONDS, "the indexer did not wait the quota out: the scenario did not happen"
    assert refused, "no read was refused: the scenario did not happen"
    assert len(refused) <= WORKERS, f"{len(refused)} reads refused during the pause for {WORKERS} workers"
    assert len(result["done"]) == LONG_FILES
    assert len(reads) - len(refused) == LONG_FILES
