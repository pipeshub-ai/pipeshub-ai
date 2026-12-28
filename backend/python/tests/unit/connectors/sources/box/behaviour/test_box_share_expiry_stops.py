"""A process that stops part way through a run, before each of its writes in turn: no end date of a share is lost.

A run writes to the graph, the sync points and the key-value store. Everything held in memory is gone with the process, so a
stop between two writes is a stop just before the second. Each scenario is therefore run once for every write of its run:
the process stops there, another starts on the same stores and runs, and the share is gone after the first run past its date.
"""

from __future__ import annotations

import inspect
from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock

import pytest
from box_behaviour_fakes import (
    FakeBoxApi,
    FakeBoxRecordsDb,
    FakeCheckpointStore,
    ready_connector,
)
from box_expiry_worlds import (
    ALICE,
    ALICE_EMAIL,
    BOB,
    BOB_EMAIL,
    CAROL,
    DAN,
    PROJECT,
    Clock,
    files_from_outside,
    run,
    seed,
    store_of,
)

from app.connectors.sources.box import connector as box_connector
from app.connectors.sources.box import expiry
from app.sources.client.box import box as box_client

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Iterable

    from app.connectors.sources.box.connector import BoxConnector


class Stopped(BaseException):
    """The process is gone: no ``except Exception`` sees it, and nothing it does later reaches a store."""


class World:
    """One Box, and the stores of one connector whose processes come and go. Shares end two days from now."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.api, self.db, self.points, self.clock = FakeBoxApi(), FakeBoxRecordsDb(), FakeCheckpointStore(), Clock()
        monkeypatch.setattr(box_client, "HTTPAdapter", lambda **_pool: self.api)
        monkeypatch.setattr(expiry, "utc_now", self.clock.utc_now)
        seed(self.api, self.db)
        self.ends = self.clock.now + timedelta(days=2)
        self.writes, self.stop_at = 0, 0
        self._count(self.db, (n for n in dir(self.db) if n.startswith(("on_", "remove_", "withdraw_", "link_", "unlink_"))
                              and inspect.iscoroutinefunction(getattr(self.db, n))))
        self._count(self.points, ("update_sync_point", "delete_sync_point"))

    def _count(self, store: object, writes: Iterable[str]) -> None:
        for name in writes:
            async def counted(*args: Any, real: Any = getattr(store, name), **kwargs: Any) -> Any:  # noqa: ANN401
                self.writes += 1
                if self.stop_at and self.writes >= self.stop_at:
                    raise Stopped
                return await real(*args, **kwargs)

            setattr(store, name, counted)

    async def process(self) -> BoxConnector:
        store = store_of(self.points)
        self._count(store, ("set_config", "delete_config", "create_config_if_absent"))  # update_config saves with set_config
        connector = await ready_connector(self.db, self.points, config_service=store)
        connector.notify = AsyncMock()
        return connector

    async def stopped_before_write(self, at: int, connector: BoxConnector) -> bool:
        """A run whose process stops before its write number ``at``. Whether the run came that far."""
        self.writes, self.stop_at = 0, at
        try:
            await run(connector)
        except Stopped:
            pass
        finally:
            self.stop_at = 0
        return self.writes >= at


async def stops_that_lose_a_date(
    monkeypatch: pytest.MonkeyPatch, start: Callable[[World], Awaitable[BoxConnector]], bobs: set[str],
) -> tuple[int, list[int]]:
    """``start`` gives the process whose next run is stopped. How many writes that run makes, and before which of them a
    stop leaves Bob some of ``bobs`` past the end of his share."""
    lost: list[int] = []
    at, stopped = 0, True
    while stopped:
        at += 1
        world = World(monkeypatch)
        stopped = await world.stopped_before_write(at, await start(world))
        restarted = await world.process()
        world.clock.now += timedelta(hours=1)
        await run(restarted)
        assert bobs <= world.db.readable(BOB_EMAIL)
        world.clock.now = world.ends + timedelta(minutes=5)
        world.api.remove_ended(world.clock.now)
        await run(restarted)
        if bobs & world.db.readable(BOB_EMAIL):
            lost.append(at)
    return at - 1, lost


@pytest.mark.parametrize("who", ["new in PipesHub", "back from inactive", "added to a group"])
async def test_a_stop_while_an_ordinary_sync_reads_someones_root_loses_no_end_date(monkeypatch, who) -> None:
    """Three ways an ordinary sync comes to read Bob's root, where it finds a file that only he can open. Once that file is
    stored nothing reads it again, so its share's end date has to be kept before."""
    async def start(world: World) -> BoxConnector:
        api = world.api
        files_from_outside(api, "doc-ext")
        api.add_group("g-new", "New", ())
        if who == "added to a group":
            api.collaborate("doc-ext", "g-new", kind="group", expires_at=world.ends)
        else:
            api.collaborate("doc-ext", BOB, expires_at=world.ends)
        if who == "new in PipesHub":
            world.db.active_emails.discard(BOB_EMAIL)
        elif who == "back from inactive":
            api.set_status(BOB, "inactive")
        connector = await world.process()
        await run(connector)
        assert "doc-ext" not in world.db.records
        if who == "new in PipesHub":
            world.db.active_emails.add(BOB_EMAIL)
        elif who == "back from inactive":
            api.set_status(BOB, "active")
            api.add_event("EDIT_USER", {"type": "user", "id": BOB})
        else:
            api.memberships["g-new"].append(BOB)
            api.add_event("GROUP_ADD_USER", {"type": "user", "id": BOB},
                          additional_details={"group_id": "g-new", "group_name": "New"})
        world.clock.now += timedelta(hours=1)
        return connector

    writes, lost = await stops_that_lose_a_date(monkeypatch, start, {"doc-ext"})

    assert lost == []
    assert writes > 10


async def test_a_stop_while_what_an_owner_has_is_read_again_loses_no_end_date(monkeypatch) -> None:
    """Alice uses Box but not PipesHub, and was switched off for a while, in which Bob's share of Project was given a date. Once
    Alice is back, what Alice owns is read again, and the grant on Alice's drive comes when that is done: then nothing reads it
    again."""
    async def start(world: World) -> BoxConnector:
        world.db.active_emails.discard(ALICE_EMAIL)
        shared = world.api.collaborate("f-proj", BOB)
        connector = await world.process()
        await run(connector)
        world.api.set_status(ALICE, "inactive")
        await run(connector)
        world.api.end_on(shared, world.ends)
        world.api.set_status(ALICE, "active")
        world.clock.now += timedelta(hours=1)
        return connector

    writes, lost = await stops_that_lose_a_date(monkeypatch, start, PROJECT)

    assert lost == []
    assert writes > 10


@pytest.mark.parametrize("walk", ["the first", "a later one, after end dates set with no event"])
async def test_a_stop_during_a_full_walk_loses_no_end_date(monkeypatch, walk) -> None:
    """The walk keeps its place after every root, as a large company's does every few. The restarted one skips the roots it
    kept, so their end dates have to be kept with them."""
    monkeypatch.setattr(box_connector, "CHECKPOINT_EVERY", 1)
    shared = {"f-proj", "doc-top", "doc-carol", "doc-dan"}

    async def start(world: World) -> BoxConnector:
        api = world.api
        api.add_file("doc-carol", "carol.txt", CAROL)
        api.add_file("doc-dan", "dan.txt", DAN)
        collabs = [api.collaborate(i, BOB, expires_at=world.ends if walk == "the first" else None) for i in sorted(shared)]
        connector = await world.process()
        if walk == "the first":
            return connector
        await run(connector)
        for collab in collabs:
            api.end_on(collab, world.ends)
        world.points.sync_points.clear()  # as the platform does before a full sync
        world.clock.now += timedelta(hours=1)
        return await world.process()

    writes, lost = await stops_that_lose_a_date(monkeypatch, start, shared | PROJECT)

    assert lost == []
    assert writes > 20


async def test_a_stop_while_an_ended_share_goes_leaves_no_grant_without_a_date(monkeypatch) -> None:
    """Carol's account is switched on again, and what Carol sees is read: Project among it, where Bob's share ended half an hour ago.
    The graph takes no write of Project in that run or the next, so only the removal of Bob's own grant can end it. Once the read
    has replaced Project's end dates in the schedule, nothing else knows of that share."""
    left: list[int] = []
    at, stopped = 0, True
    while stopped:
        at += 1
        world = World(monkeypatch)
        world.api.collaborate("f-proj", BOB, expires_at=world.ends)
        world.api.collaborate("f-proj", CAROL)
        connector = await world.process()
        await run(connector)
        world.api.set_status(CAROL, "inactive")
        await run(connector)
        assert bool(PROJECT & world.db.readable(BOB_EMAIL))
        world.api.set_status(CAROL, "active")
        world.clock.now = world.ends + timedelta(minutes=30)
        world.api.remove_ended(world.clock.now)
        world.db.fail_write_for.add("f-proj")
        stopped = await world.stopped_before_write(at, connector)

        await run(await world.process())

        if PROJECT & world.db.readable(BOB_EMAIL):
            left.append(at)
    assert left == []
    assert at > 10
