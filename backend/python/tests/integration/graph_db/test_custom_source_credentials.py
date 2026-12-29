"""The type's own writes over the real stores. Two calls that change a source's push credential at once: the write is
conditional on the row each of them read, so one starts again and nothing it replaced or removed comes back. And a
source whose start-up check has not succeeded is read by nobody.

Environment: NEO4J_IT_URI, ARANGO_IT_URL (see ``tests/integration/real_graph.py``), PG_CORE_URL.
"""

from __future__ import annotations

import asyncio
import contextvars
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import AccessLimit, PermissionModel
from app.config.constants.arangodb import CollectionNames as C
from app.connectors.sources.custom_source import credentials
from app.connectors.sources.custom_source.connector import check_every_source
from app.core.org_context import for_org
from tests.integration.graph_db.test_custom_source_graph_writes import (
    World,
    _connect,
    _disconnect,
)

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

ONE, TWO = "ingest-one", "ingest-two"


class Together:
    """The provider, with the first read of each of ``callers`` held until all of them have read."""

    def __init__(self, provider: Any, callers: int) -> None:  # noqa: ANN401
        self.provider = provider
        self.barrier = asyncio.Barrier(callers)
        self.read: set[asyncio.Task] = set()
        self.refused_writes = 0

    async def get_document(self, key: str, collection: str, **kwargs: Any) -> Any:  # noqa: ANN401
        found = await self.provider.get_document(key, collection, **kwargs)
        if (task := asyncio.current_task()) not in self.read:
            self.read.add(task)
            await self.barrier.wait()
        return found

    async def update_node_fields_if_match(self, *args: Any) -> bool:  # noqa: ANN401
        written = await self.provider.update_node_fields_if_match(*args)
        self.refused_writes += not written
        return written


class Source:
    def __init__(self, world: World) -> None:
        self.world = world
        self.admin = {"userId": "admin", "orgId": world.org, "principalKind": "human"}

    async def set(self, **fields: object) -> None:
        await self.world.provider.batch_update_nodes(
            [{"_key": self.world.conn, "id": self.world.conn, **fields}], C.APPS.value)

    async def bound(self) -> list[str]:
        app = await self.world.provider.get_document(self.world.conn, C.APPS.value, raise_on_error=True)
        return list(app.get("ingestCredentials") or ())

    async def attach(self, client: str, store: Any = None) -> list[str]:  # noqa: ANN401
        return await credentials.attach(
            store or self.world.provider, self.admin, self.world.conn, client, is_admin=True)

    async def detach(self, client: str, store: Any = None) -> None:  # noqa: ANN401
        await credentials.detach(store or self.world.provider, self.admin, self.world.conn, client, is_admin=True)


@pytest.fixture(params=["neo4j", "arango", "postgres"])
async def source(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Source]:
    provider = await _connect(request.param, monkeypatch)
    world = World(provider)
    with for_org(world.org, job="custom-source-test"):
        await world.seed()
        made = Source(world)
        await made.set(type="Custom Source", ingestMode="push")
        await world.open_doors()
        try:
            yield made
        finally:
            try:
                await world.clean()
            finally:
                await _disconnect(provider)


async def test_bind_replace_and_unbind_one_after_another(source: Source) -> None:
    # The field absent, then holding a list, then holding an empty one: each is what the next write expects.
    assert await source.attach(ONE) == []
    assert await source.bound() == [ONE]
    assert await source.attach(TWO) == [ONE]
    await source.detach(TWO)
    assert await source.bound() == []
    assert await source.attach(ONE) == []
    assert await source.bound() == [ONE]


@pytest.mark.parametrize("before", [[], ["ingest-old"]], ids=["first-credential", "replacing-one"])
async def test_of_two_binds_at_once_one_replaces_the_other(source: Source, before: list[str]) -> None:
    for client in before:
        await source.attach(client)
    store = Together(source.world.provider, 2)

    one, two = await asyncio.gather(source.attach(ONE, store), source.attach(TWO, store))

    kept = await source.bound()
    assert len(kept) == 1
    # Every client that was made is either the one accepted or reported to its caller as replaced, once.
    assert sorted(kept + one + two) == sorted([*before, ONE, TWO])
    assert store.refused_writes == 1


async def test_an_unbind_and_a_bind_at_once_never_bring_the_removed_client_back(source: Source) -> None:
    await source.attach(ONE)
    store = Together(source.world.provider, 2)

    _, replaced = await asyncio.gather(source.detach(ONE, store), source.attach(TWO, store))

    assert await source.bound() == [TWO]
    assert replaced in ([], [ONE])
    assert store.refused_writes == 1


async def test_nothing_is_bound_once_the_source_is_marked_for_removal(source: Source) -> None:
    class MarkedAfterRead(Together):
        async def get_document(self, key: str, collection: str, **kwargs: Any) -> Any:  # noqa: ANN401
            found = await super().get_document(key, collection, **kwargs)
            if len(self.read) == 1 and found.get("status") is None:
                await source.set(status="DELETING")
            return found

    with pytest.raises(credentials.Refused) as refused:
        await source.attach(ONE, MarkedAfterRead(source.world.provider, 1))

    assert refused.value.code == "source_deleting"
    assert await source.bound() == []


async def test_a_source_that_is_not_confirmed_is_read_by_nobody_until_it_is(source: Source) -> None:
    w = source.world
    ann = w.people["ann"][1]
    await w.provider.batch_update_nodes([{"_key": w.conn, "id": w.conn, "createdBy": ann}], C.APPS.value)
    item = await w.item(f"item-{w.conn}", None, "ann", "bob")
    assert await w.readers(item) == {"ann", "bob"}

    assert await w.processor.close_until_checked(w.conn)
    assert await w.readers(item) == set()
    assert not await w.processor.clear_access_limit(w.conn, PermissionModel.RECORD_LEVEL)  # NONE to everyone else
    assert await w.readers(item) == set()

    assert await w.processor.reopen_after_check(w.conn, PermissionModel.RECORD_LEVEL, only_unshared=True)
    assert await w.readers(item) == {"ann", "bob"}

    # Closed for good: the start-up check neither reopens it nor marks it to be tried again.
    await w.processor.close_until_checked(w.conn)
    await w.processor.set_access_limit(w.conn, AccessLimit.NONE)
    assert not await w.processor.reopen_after_check(w.conn, PermissionModel.RECORD_LEVEL, only_unshared=True)
    assert not await w.processor.close_until_checked(w.conn)
    assert await w.readers(item) == set()


async def test_another_organization_cannot_reopen_a_source(source: Source) -> None:
    w = source.world
    assert await w.processor.close_until_checked(w.conn)

    async def as_another_org() -> bool:
        with for_org(f"other-{w.org}", job="custom-source-test"):
            return await w.processor.reopen_after_check(w.conn, PermissionModel.RECORD_LEVEL, only_unshared=False)

    assert not await asyncio.create_task(as_another_org(), context=contextvars.Context())
    app = await w.provider.get_document(w.conn, C.APPS.value, raise_on_error=True)
    assert (app.get("accessLimit"), app.get("accessCheckPending")) == (AccessLimit.NONE.value, True)


class OneOrg:
    """The provider, listing only ``org``: the store holds other tests' orgs too, and the pass writes what it checks."""

    def __init__(self, provider: Any, org: str) -> None:  # noqa: ANN401
        self.provider, self.org = provider, org

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401
        return getattr(self.provider, name)

    async def get_all_orgs(self, **kwargs: Any) -> list:  # noqa: ANN401
        return [o for o in await self.provider.get_all_orgs(**kwargs) if (o.get("_key") or o.get("id")) == self.org]


async def test_the_start_up_pass_reads_and_settles_the_sources_of_a_real_store(source: Source) -> None:
    w = source.world

    async def open_graph() -> OneOrg:
        return OneOrg(w.provider, w.org)

    async def open_processor(_org: str) -> Any:  # noqa: ANN401
        return w.processor

    async def pass_over_the_store() -> bool:
        # start-up runs it with no org bound, and it binds each in turn
        return await asyncio.create_task(check_every_source(open_graph, open_processor), context=contextvars.Context())

    async def stored() -> tuple:
        app = await w.provider.get_document(w.conn, C.APPS.value, raise_on_error=True)
        return app.get("accessLimit"), app.get("accessCheckPending")

    assert await w.processor.close_until_checked(w.conn)
    assert await w.processor.close_until_checked(w.conn)  # again: still closed until checked
    assert await pass_over_the_store()
    assert await stored() == (None, None)

    # a grant that arrives before the reopening keeps it closed, and the next pass closes it for good
    await w.processor.close_until_checked(w.conn)
    await source.set(orgGrantsAllowed=True)
    assert not await w.processor.reopen_after_check(w.conn, PermissionModel.RECORD_LEVEL, only_unshared=True)
    assert await stored() == (AccessLimit.NONE.value, True)
    assert await pass_over_the_store()
    assert await stored() == (AccessLimit.NONE.value, None)


async def test_a_group_written_before_the_reopening_keeps_the_source_closed(source: Source) -> None:
    w = source.world
    assert await w.processor.close_until_checked(w.conn)
    group = f"group-{w.conn}"
    await w.provider.batch_upsert_nodes([{
        "id": group, "orgId": w.org, "connectorId": w.conn, "name": "Sales", "externalGroupId": group,
        "connectorName": "CUSTOM_SOURCE", "createdAtTimestamp": 1, "updatedAtTimestamp": 1,
    }], collection=C.GROUPS.value)
    try:
        assert not await w.processor.reopen_after_check(w.conn, PermissionModel.RECORD_LEVEL, only_unshared=True)
        assert await w.processor.reopen_after_check(w.conn, PermissionModel.RECORD_LEVEL, only_unshared=False)
    finally:
        await w.provider.delete_nodes([group], C.GROUPS.value)
