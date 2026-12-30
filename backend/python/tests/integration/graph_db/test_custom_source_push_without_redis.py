"""A removal of a source is saved and holds while Redis is away and a push of new texts of the same source waits for it.
Whoever is given access finds the item in search within seconds, also with a list of what they may read saved a moment before.

The producer, the caches of access and their invalidation are the service's own, over the Redis at REDIS_IT_HOST /
REDIS_IT_PORT (a database number of its own, emptied first), reached through a line that can be closed or fall silent.
"""
from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import logging
import os
import time
import types
from typing import TYPE_CHECKING

import pytest
import redis.asyncio as aioredis

from app import connectors_main, edition_services
from app.config.configuration_service import ConfigurationService
from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.service import config_node_constants
from app.connectors.sources.custom_source import writer
from app.connectors.sources.custom_source.contract import LIMITS
from app.services.cache import invalidation_hooks as hooks
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
from app.services.messaging.messaging_factory import MessagingFactory
from app.services.messaging.utils import MessagingUtils
from app.services.permissions.epochs import create_epoch_counters
from app.services.redis.connection_provider_factory import reset_redis_provider_registry
from tests.integration.graph_db.test_custom_source_old_text import (  # noqa: F401 - the fixtures
    Pushed,
    access,
    p,
    source,
)
from tests.support import it_backends

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

pytestmark = [pytest.mark.integration, pytest.mark.timeout(600)]

DB = int(os.environ.get("REDIS_IT_DB", "12"))  # emptied by each test: two runs at a time need one each
# As the class defines them: the fixture of the source replaces both.
FACTORY = MessagingFactory.__dict__["create_producer"]
PRODUCER_CONFIG = MessagingUtils.__dict__["create_producer_config_from_service"]
NAMES = [f"n{n}" for n in range(25)]
# The removal waits for its own drop and its own messages, never for those of the push.
MOST = 25.0
logger = logging.getLogger("custom-source-without-redis")


class Line:
    """The way to Redis: open, closed (connections are refused) or silent (taken, and nothing ever answers)."""

    def __init__(self, host: str, port: int) -> None:
        self._there, self.silent, self.port, self._server = (host, port), False, 0, None
        self._writers: set[asyncio.StreamWriter] = set()

    async def open(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        self._server.close()
        for end in list(self._writers):
            end.transport.abort()

    async def leave(self, away: str) -> None:
        if away == "closed":
            await self.close()
        else:
            self.silent = True

    async def back(self, away: str) -> None:
        if away == "closed":
            await self.open()
        else:
            self.silent = False

    async def _serve(self, reader: asyncio.StreamReader, back: asyncio.StreamWriter) -> None:
        there_reader, there = await asyncio.open_connection(*self._there)
        self._writers |= {back, there}

        async def pipe(come: asyncio.StreamReader, go: asyncio.StreamWriter) -> None:
            with contextlib.suppress(OSError):
                while data := await come.read(65536):
                    if not self.silent:
                        go.write(data)
                        await go.drain()
            go.close()

        await asyncio.gather(pipe(reader, there), pipe(there_reader, back))
        self._writers -= {back, there}


class Wired:
    def __init__(self, pushed: Pushed, line: Line, redis: aioredis.Redis, searching: AccessibleRecordsCache) -> None:
        self.p, self.line, self.redis, self.searching = pushed, line, redis, searching

    async def finds(self, name: str) -> bool:
        found = await self.p.provider.get_accessible_virtual_record_ids(self.p.world.people[name][1], self.p.world.org)
        return self.p.id("doc") in found.values()

    async def has_saved_lists(self) -> bool:
        return bool(await self.redis.exists(self.searching._user_connector_key(self.p.world.org, self.p.world.conn)))

    async def announced(self, external_id: str) -> list[str]:
        """What the broker holds of the item for indexing."""
        found = []
        async for stream in self.redis.scan_iter("record-events*", _type="stream"):
            for _, fields in await self.redis.xrange(stream):
                message = json.loads(fields["value"])
                if message["payload"].get("recordId") == self.p.id(external_id):
                    found.append(message["eventType"])
        return found

    async def reads(self) -> dict[str, bool]:
        """How ann still reaches the item: by a search, by its link, on the page of its container."""
        key, (user_key, user_id) = self.p.id("doc"), self.p.world.people["ann"]
        found = await self.p.provider.get_accessible_virtual_record_ids(user_id, self.p.world.org)
        may_open = await self.p.provider.check_access(user_key, self.p.world.org, node_ids=[key])
        return {"search": key in found.values(), "link": key in may_open.node_ids,
                "listing": key in await self.p.world.page(self.p.id("shelf", "container"))}


@pytest.fixture
async def wired(p: Pushed, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> AsyncIterator[Wired]:  # noqa: F811
    """With the parameter "own cache", the saved lists are on a Redis that is always there."""
    host, port = it_backends.endpoint("REDIS_IT_HOST"), int(os.environ.get("REDIS_IT_PORT", "6379"))
    redis = aioredis.Redis(host=host, port=port, db=DB, decode_responses=True)
    await redis.flushdb()
    line, state, config = Line(host, port), connectors_main.app.state, p.source.config
    await line.open()
    config.put(config_node_constants.REDIS.value, {"host": "127.0.0.1", "port": line.port, "db": DB})
    config.get_redis_config = types.MethodType(ConfigurationService.get_redis_config, config)
    monkeypatch.setenv("MESSAGE_BROKER", "redis")
    if getattr(request, "param", None) == "own cache":
        monkeypatch.setenv("REDIS_CACHE_URL", f"redis://{host}:{port}/{DB}")
    monkeypatch.setattr(MessagingFactory, "create_producer", FACTORY)
    monkeypatch.setattr(MessagingUtils, "create_producer_config_from_service", PRODUCER_CONFIG)
    monkeypatch.setitem(hooks._state, "invalidator", None)
    monkeypatch.setitem(hooks._epochs, "counters", None)
    reset_redis_provider_registry()
    cache = await AccessibleRecordsCache.create(logger, config)
    searching = await AccessibleRecordsCache.create(logger, config)  # a search runs in another process
    assert cache.enabled and searching.enabled
    hooks.init_accessible_records_invalidator(logger, cache, p.provider)
    hooks.init_permission_epochs(await create_epoch_counters(config))
    monkeypatch.setattr(p.provider, "accessible_records_cache", searching, raising=False)  # used on Neo4j only
    content = state.custom_source_writer._content
    await connectors_main.start_custom_source_writer(connectors_main.app, content.store, config, logger)
    state.custom_source_writer._content = content
    try:
        yield Wired(p, line, redis, searching)
    finally:
        await line.close()
        await cache.close()
        await searching.close()
        await redis.flushdb()
        await redis.aclose()
        reset_redis_provider_registry()


async def _revoked(p: Pushed) -> None:  # noqa: F811
    await p.send("/access/changes", changes=[
        {"entity": "item", "id": "doc", "version": 3, "baseVersion": 2, "remove": [{"type": "user", "email": "ann@x.io"}]}])


async def _deleted(p: Pushed) -> None:  # noqa: F811
    await p.send("/delete", deletes=[{"entity": "item", "id": "doc", "version": 3}])


@pytest.mark.parametrize("remove", [_revoked, _deleted])
@pytest.mark.parametrize("away", ["silent", "closed"])
async def test_a_removal_beside_a_large_push_holds_while_redis_is_away(
    wired: Wired, away: str, remove: Callable[[Pushed], Awaitable[None]],
) -> None:
    pushed = wired.p
    await pushed.boxes({"id": "shelf", "version": 1, "access": access(1, "ann")})
    await pushed.item(2, container="shelf", access=access(2, "ann"))
    assert await wired.reads() == {"search": True, "link": True, "listing": True}
    pushed.world.made[C.RECORDS.value] |= {pushed.id(name) for name in NAMES}
    await wired.line.leave(away)
    started = time.monotonic()
    push = asyncio.create_task(pushed.send("/items", items=[
        {"id": n, "version": 1, "title": n, "container": "box", "access": access(1, "ann"), "content": {"text": n}} for n in NAMES]))
    ended: list[float] = []
    push.add_done_callback(lambda _push: ended.append(time.monotonic()))
    while await pushed.record("n24") is None:
        assert not push.done(), await push
        await asyncio.sleep(0.02)
    saved = time.monotonic()

    await remove(pushed)

    answered = time.monotonic()
    assert not any((await wired.reads()).values()), "read after the removal was answered"
    await push
    await asyncio.sleep(0)
    pushed_in = ended[0] - started
    logger.warning("MEASURED %s %s: removal %.1f s, push %.1f s", away, remove.__name__, answered - saved, pushed_in)
    assert answered - saved < MOST
    assert max(answered - started, pushed_in) < LIMITS["serverSeconds"]
    for name in NAMES:
        assert (await pushed.record(name))["indexingStatus"] == "NOT_STARTED", "the sweep for stranded records looks for these"
        assert await wired.announced(name) == []

    await wired.line.back(away)
    async with asyncio.timeout(40):  # the caches are dropped as soon as Redis is back
        while hooks.get_accessible_records_invalidator().cache._pending_deletes or getattr(writer, "_DROPPING", ()):
            assert not any((await wired.reads()).values())
            await asyncio.sleep(0.2)
    assert not any((await wired.reads()).values())


@pytest.mark.parametrize("wired", ["own cache"], indirect=True)
@pytest.mark.parametrize("remove", [_revoked, _deleted])
async def test_a_removal_is_gone_from_the_lists_on_a_redis_of_their_own_while_the_other_is_silent(
    wired: Wired, remove: Callable[[Pushed], Awaitable[None]],
) -> None:
    pushed = wired.p
    await pushed.boxes({"id": "shelf", "version": 1, "access": access(1, "ann")})
    await pushed.item(2, container="shelf", access=access(2, "ann"))
    # What those pushes still drop a little later must not be taken for the removal's own drop.
    async with asyncio.timeout(60):
        while hooks.get_accessible_records_invalidator()._settling:  # noqa: ASYNC110
            await asyncio.sleep(0.1)
    assert await wired.reads() == {"search": True, "link": True, "listing": True}
    saved = [key async for key in wired.redis.scan_iter(f"*:cusr:*:{pushed.world.conn}")]
    # Only this class answers a search from saved lists: a class that builds on it, and the other stores, read it live.
    assert bool(saved) == (type(pushed.provider) is Neo4jProvider), saved

    async def of_another_search() -> dict[str, str]:
        return {"v-doc": pushed.id("doc")}

    # One that is there whatever the store: it has to go as well.
    await pushed.provider.accessible_records_cache.get_or_compute_user_connector(
        pushed.world.org, pushed.world.conn, "another", of_another_search)
    assert [key async for key in wired.redis.scan_iter(f"*:cusr:*:{pushed.world.conn}")]
    await wired.line.leave("silent")
    started = time.monotonic()

    await remove(pushed)

    answered = time.monotonic() - started
    assert [key async for key in wired.redis.scan_iter(f"*:cusr:*:{pushed.world.conn}")] == []
    assert not any((await wired.reads()).values()), "read after the removal was answered"
    logger.warning("MEASURED own cache %s: removal %.1f s", remove.__name__, answered)
    assert answered < LIMITS["serverSeconds"]


async def test_with_redis_there_the_push_is_announced_once_and_queued(wired: Wired) -> None:
    pushed = wired.p
    pushed.world.made[C.RECORDS.value] |= {pushed.id(name) for name in NAMES}
    await pushed.send("/items", items=[
        {"id": n, "version": 1, "title": n, "container": "box", "access": access(1, "ann"), "content": {"text": n}} for n in NAMES])
    for name in NAMES:
        assert (await pushed.record(name))["indexingStatus"] == "QUEUED"
        assert await wired.announced(name) == ["newRecord"]


INSIDE = access(2, "ann", inherit="container")
BOB = [{"type": "user", "email": "bob@x.io"}]


def _to(group: str) -> dict:
    return access(2, grants=[{"type": "group", "id": group}])


def _added(entity: str, name: str, version: int) -> tuple[str, dict]:
    return "/access/changes", {"changes": [{"entity": entity, "id": name, "version": version + 1, "baseVersion": version, "add": BOB}]}


def _group(name: str, version: int, *members: str, **more: object) -> tuple[str, dict]:
    return "/groups", {"groups": [{"id": name, "name": name, "version": version, "members": [f"{m}@x.io" for m in members], **more}]}


def _item(version: int, **more: object) -> tuple[str, dict]:
    return "/items", {"items": [{"id": "doc", "version": version, "title": "doc", "container": "box", **more}]}


#: How the item is before, and the request that lets bob in.
OPENED = {
    "a reader is added": ({"access": access(2, "ann")}, _added("item", "doc", 2)),
    "a longer list": ({"access": access(2, "ann")}, _item(3, access=access(3, "ann", "bob"))),
    "a member of a group": ({"access": _to("team")}, _group("team", 2, "bob")),
    "a group that is sent after the item": ({"access": _to("late")}, _group("late", 1, "bob")),
    "a group that is back": ({"access": _to("gone")}, _group("gone", 3, "bob", restoreOf=2)),
    "a reader of the container": ({"access": INSIDE}, _added("container", "box", 1)),
    "another container": ({"access": INSIDE}, _item(3, container="other", access=access(3, "ann", inherit="container"))),
    "an item above that is sent after the item": ({"access": access(2, "ann", inherit="parent"), "parent": "late"}, ("/items", {"items": [
        {"id": "late", "version": 1, "title": "late", "container": "box", "access": access(1, "bob"), "content": {"text": "late"}}]})),
    "inherits from the item above": ({"access": access(2, "ann"), "parent": "top"}, _item(
        3, parent="top", access=access(3, "ann", inherit="parent"))),
    "another item above": ({"access": access(2, "ann", inherit="parent"), "parent": "under"}, _item(
        3, parent="top", access=access(3, "ann", inherit="parent"))),
}


async def _within(seconds: float, holds: Callable[[], Awaitable[bool]]) -> bool:
    end = time.monotonic() + seconds
    while True:
        if (held := await holds()) or time.monotonic() > end:
            return held
        await asyncio.sleep(0.1)


@pytest.mark.parametrize("how", OPENED)
async def test_who_is_given_access_finds_the_item_within_seconds(wired: Wired, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    pushed, (before, (path, body)) = wired.p, OPENED[how]
    if path == "/groups":  # only these cases are given groups; the others run with what is offered as it is
        edition = edition_services.custom_source_edition()

        async def with_groups(org_id: str) -> frozenset[str]:
            return await edition.capabilities(org_id) | {"groups"}

        monkeypatch.setattr(edition_services, "custom_source_edition", lambda: dataclasses.replace(edition, capabilities=with_groups))
        for path_before, body_before in (_group("team", 1), _group("gone", 1), (
                "/delete", {"deletes": [{"entity": "group", "id": "gone", "version": 2}]})):
            await pushed.send(path_before, **body_before)
    await pushed.item(1, "top", id="top", container="box", access=access(1, "bob"))
    await pushed.item(1, "under", id="under", container="box", access=access(1, "ann"))
    pushed.world.made[C.RECORDS.value].add(pushed.id("late"))
    await pushed.item(2, **{"container": "box", **before})
    settling = hooks._state["invalidator"]._settling
    assert await _within(30, lambda: asyncio.sleep(0, not settling)), "a drop still owed for the steps above would hide a missing one"
    assert not await wired.finds("bob")
    assert not await wired.finds("bob"), "read again, from the saved list"
    assert await wired.has_saved_lists() == (type(pushed.provider) is Neo4jProvider)  # the others read the store each time

    await pushed.send(path, **body)

    assert await _within(6, lambda: wired.finds("bob"))


@pytest.mark.parametrize("how", ["a second grant within the five seconds", "one reader out, one in"])
async def test_who_is_given_access_beside_another_change_finds_the_item(wired: Wired, how: str) -> None:
    pushed = wired.p
    await pushed.item(1, "other", id="other", container="box", access=access(1, "ann"))
    await pushed.item(2, container="box", access=access(2, "ann"))
    settling = hooks._state["invalidator"]._settling
    assert await _within(30, lambda: asyncio.sleep(0, not settling)), "a drop still owed for the steps above would hide a missing one"
    assert not await wired.finds("bob")
    if how == "one reader out, one in":
        assert await wired.finds("ann")
        path, body = _item(3, access=access(3, "bob"))
        await pushed.send(path, **body)
        assert not await wired.finds("ann"), "the loss counts at once"
    else:
        path, body = _added("item", "other", 1)
        await pushed.send(path, **body)
        assert not await wired.finds("bob"), "and the list is saved again, inside the five seconds"
        path, body = _added("item", "doc", 2)
        await pushed.send(path, **body)
    assert await _within(6, lambda: wired.finds("bob"))
