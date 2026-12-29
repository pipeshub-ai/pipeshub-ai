"""A push is answered only when the cached access it took away is gone, with the counters and the maps on two Redis servers.

``REDIS_CACHE_URL`` puts the maps that a search reads on a server of their own. The other server, which holds the
counters, can then be away or slow while every search still reads its map. The writer, the notices it sends and the
cache are the service's own; the two servers are stood in for. No database.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.connectors.sources.custom_source import writer
from app.connectors.sources.custom_source.model import DeleteTarget, IngestContext
from app.services.cache import accessible_records_cache
from app.services.cache import invalidation_hooks as hooks
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.permissions.epochs import RedisEpochCounters
from tests.support.loop_clock import virtual_loop_time

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

CONTEXT = IngestContext("o1", "s1", "u", "c", "r", frozenset())
SHARED, OWN = 20, 8  # seconds until a silent server is given up: 5 s and 2 s a try, each tried four times
LIMIT = 38


class Counters:
    """The main server. ``silent``: every command is given up after ``seconds``. Otherwise it answers after them."""

    def __init__(self, seconds: float, *, silent: bool) -> None:
        self._seconds, self._silent = seconds, silent

    async def _command(self, *_: object, **__: object) -> list:
        await asyncio.sleep(self._seconds)
        if self._silent:
            raise TimeoutError
        return ["server", 1]

    set = incr = eval = _command

    async def bump(self, _org: str | None) -> None:
        """As the cache of who sees what does it: one command, and never an error."""
        await asyncio.sleep(self._seconds)


class Maps:
    """The server with the maps, there all the time."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, str]] = {}

    async def hget(self, key: str, field: str) -> str | None:
        return self.held.get(key, {}).get(field)

    def pipeline(self, *, transaction: bool = True) -> Maps:
        return self

    async def __aenter__(self) -> Maps:
        self._going: list[str] = []
        return self

    async def __aexit__(self, *_: object) -> None:
        return

    def delete(self, key: str) -> None:
        self._going.append(key)

    async def execute(self) -> None:
        for key in self._going:
            self.held.pop(key, None)


class Told:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, shared: Counters, own: Counters) -> None:
        logger = logging.getLogger("drop-before-answer")
        self.maps = Maps()
        monkeypatch.setitem(hooks._scope_cache, "cache", shared)
        monkeypatch.setitem(hooks._epochs, "counters", RedisEpochCounters(lambda: shared))
        monkeypatch.setitem(hooks._state, "invalidator", None)
        here = AccessibleRecordsCache(logger, self.maps, 300, True, epoch_client=own)
        hooks.init_accessible_records_invalidator(logger, here, MagicMock())
        # A search runs in another process, with a cache object of its own over the same servers.
        self.search = AccessibleRecordsCache(logger, self.maps, 300, True, epoch_client=own)
        self.fill()

        async def drop(org_id: str, connector_id: str) -> None:
            await hooks.notify_connector_permissions_changed(connector_id, org_id, at_once=True)

        async def transaction(_ctx: object, group: list, *_: object) -> tuple:
            return {w.index: writer.WrittenOutcome(w.index, w.entity, w.external_id, result="applied") for w in group}, writer._Tell(), True

        store = MagicMock(graph_provider=SimpleNamespace(is_write_conflict=lambda _e: False))
        monkeypatch.setattr(writer, "ingest_rows_for", lambda _provider: MagicMock())
        self.writer = writer.Writer(
            SimpleNamespace(data_store_provider=store), MagicMock(), drop, AsyncMock(), turns=writer.Turns(1))
        self.writer.send_unsent = AsyncMock()
        self.writer._transaction = transaction
        monkeypatch.setattr(writer.people, "resolve", AsyncMock(return_value={}))

    def fill(self, source: str = "s1") -> None:
        """As a search does that finds no map."""
        self.maps.held[self.search._user_connector_key("o1", source)] = {"ann": json.dumps({"t": int(time.time()), "m": {"vrid": "doc"}})}

    async def reads(self, source: str = "s1") -> dict[str, str] | None:
        return await self.search.peek_user_connector("o1", source, "ann")


@pytest.fixture
async def told(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[..., Awaitable[Told]]]:
    # What waits here waits on the loop: its clock moves by those waits alone, and the code under test reads it too.
    virtual_loop_time(monkeypatch)
    clock = SimpleNamespace(monotonic=asyncio.get_running_loop().time, time=time.time)
    for module in (writer, accessible_records_cache):
        monkeypatch.setattr(module, "time", clock)
    before = asyncio.all_tasks()

    async def of(shared: Counters, own: Counters) -> Told:
        made = Told(monkeypatch, shared, own)
        assert await made.reads() == {"vrid": "doc"}
        return made

    yield of
    left = asyncio.all_tasks() - before - {asyncio.current_task()}
    for task in left:
        task.cancel()
    await asyncio.gather(*left, return_exceptions=True)


@pytest.mark.parametrize("count", [1, 30], ids=["one group", "two groups"])
@pytest.mark.parametrize("away", ["silent", "slow"])
async def test_a_removal_is_answered_when_no_search_reads_the_old_map(
    told: Callable[..., Awaitable[Told]], away: str, count: int,
) -> None:
    if away == "silent":
        made = await told(Counters(SHARED, silent=True), Counters(OWN, silent=True))
    else:
        made = await told(Counters(1.5, silent=False), Counters(1.5, silent=False))
    loop = asyncio.get_running_loop()
    started = loop.time()

    outcomes = await made.writer.delete(CONTEXT, [DeleteTarget("item", f"d{n}", 2) for n in range(count)])

    took = loop.time() - started
    assert [o.error for o in outcomes] == [None] * count
    assert await made.reads() is None, f"answered after {took:.0f} s, and a search still reads the old map"
    assert took < LIMIT, f"answered after {took:.0f} s"


@pytest.mark.parametrize("source", ["s1", "s2"], ids=["same source", "another source"])
@pytest.mark.parametrize("away", ["silent", "there"])
async def test_a_second_removal_shortly_after_the_first_drops_the_map_too(
    told: Callable[..., Awaitable[Told]], away: str, source: str,
) -> None:
    """Neither the pause after a failure of the other server nor the grouping of changes puts it off."""
    silent = away == "silent"
    made = await told(Counters(SHARED if silent else 0, silent=silent), Counters(OWN if silent else 0, silent=silent))
    for connector_id in ("s1", source):
        made.fill(connector_id)
        assert await made.reads(connector_id) == {"vrid": "doc"}
        [outcome] = await made.writer.delete(dataclasses.replace(CONTEXT, connector_id=connector_id), [DeleteTarget("item", "one", 2)])
        assert outcome.error is None
        assert await made.reads(connector_id) is None, "a search reads the old map after the removal"


async def test_a_removal_after_the_other_server_is_back_does_not_wait_for_the_end_of_the_pause(
    told: Callable[..., Awaitable[Told]],
) -> None:
    """The server of the counters fails during the first removal, and is not asked again for a while. The maps are."""
    shared, own = Counters(SHARED, silent=True), Counters(OWN, silent=True)
    made = await told(shared, own)
    [outcome] = await made.writer.delete(CONTEXT, [DeleteTarget("item", "one", 2)])
    assert outcome.error is None
    for server in (shared, own):
        server._seconds, server._silent = 0, False
    made.fill()
    [outcome] = await made.writer.delete(CONTEXT, [DeleteTarget("item", "two", 2)])
    assert outcome.error is None
    assert await made.reads() is None, "a search reads the old map after the removal"


async def test_the_turn_is_free_while_the_caches_are_dropped(told: Callable[..., Awaitable[Told]]) -> None:
    """The next write of the source, or of any other, does not wait for a server that is away."""
    made = await told(Counters(SHARED, silent=True), Counters(OWN, silent=True))
    saved = asyncio.Event()
    transaction = made.writer._transaction

    async def seen(*given: object) -> tuple:
        saved.set()
        return await transaction(*given)

    made.writer._transaction = seen
    first = asyncio.create_task(made.writer.delete(CONTEXT, [DeleteTarget("item", "one", 2)]))
    await saved.wait()
    saved.clear()
    second = asyncio.create_task(made.writer.delete(CONTEXT, [DeleteTarget("item", "two", 2)]))
    await asyncio.wait_for(saved.wait(), 2)
    assert not first.done()
    await asyncio.gather(first, second)
    assert await made.reads() is None
