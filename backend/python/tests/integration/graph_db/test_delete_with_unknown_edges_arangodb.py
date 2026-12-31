"""A delete on an ArangoDB whose graph lists an edge collection this build does not know, as during a rolling update or
after going back to an earlier release. The delete runs in its caller's transaction, which declares its collections up
front; the collection's edges to the deleted record have to go with it."""
from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from app.connectors.core.base.data_processor import (
    data_source_entities_processor as processor_module,
)
from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
from app.core.org_context import for_org
from tests.integration.real_graph import connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

LOG = logging.getLogger("delete-unknown-edges-it")
UNKNOWN = "edgesOfANewerRelease"
SECOND = "moreEdgesOfANewerRelease"


@dataclass
class World:
    provider: object
    org: str
    begins: list[int] = field(default_factory=list)

    async def aql(self, query: str, **bind: object) -> list:
        return await self.provider.http_client.execute_aql(query, bind)

    def key(self, name: str) -> str:
        return f"{self.org}-{name}"

    async def record(self, name: str) -> None:
        await self.aql(
            "INSERT {_key: @key, orgId: @org, recordName: @key, externalRecordId: @key, recordType: 'OTHERS', "
            "origin: 'CONNECTOR', connectorName: 'DRIVE', connectorId: @org, createdAtTimestamp: 1} INTO records",
            key=self.key(name), org=self.org)

    async def edge(self, source: str, target: str) -> None:
        await self.aql("INSERT {_from: @from, _to: @to, orgId: @org} INTO @@edges", **{
            "from": f"records/{self.key(source)}", "to": f"records/{self.key(target)}", "org": self.org,
            "@edges": UNKNOWN})

    async def records(self) -> set[str]:
        keys = await self.aql("FOR r IN records FILTER r.orgId == @org RETURN r._key", org=self.org)
        return {k.removeprefix(f"{self.org}-") for k in keys}

    async def edges(self) -> set[tuple[str, str]]:
        found = await self.aql("FOR e IN @@edges FILTER e.orgId == @org RETURN [e._from, e._to]",
                               **{"@edges": UNKNOWN, "org": self.org})
        return {tuple(end.removeprefix(f"records/{self.org}-") for end in pair) for pair in found}

    async def in_transaction(self, step: object) -> object:
        with for_org(self.org, job="test"):
            return await GraphDataStore(LOG, self.provider).execute_in_transaction(step, explicit=True)

    async def delete(self, name: str) -> None:
        result = await self.in_transaction(lambda tx: tx.delete_single_record(self.key(name)))
        assert result["success"], result


def _processor(world: World) -> processor_module.DataSourceEntitiesProcessor:
    processor = processor_module.DataSourceEntitiesProcessor(LOG, GraphDataStore(LOG, world.provider), MagicMock())
    processor.org_id = world.org
    processor.messaging_producer = AsyncMock()
    return processor


async def _definitions(provider: object, method: str, path: str = "", **kwargs: object) -> None:
    client = provider.http_client
    session = await client._get_session()
    url = f"{client.base_url}/_db/{client.database}/_api/gharial/knowledgeGraph/edge{path}"
    async with session.request(method, url, **kwargs) as response:
        assert response.status in (200, 201, 202), await response.text()


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[World]:
    provider = await connect_arango(LOG, os.environ.get("UNKNOWN_EDGES_IT_DB", "delete_unknown_edges_it"))
    w = World(provider, f"org-{uuid4().hex[:10]}")
    await _definitions(provider, "POST", json={"collection": UNKNOWN, "from": ["records"], "to": ["records"]})
    try:
        for name in ("a", "b", "other", "kept"):
            await w.record(name)
        for source, target in (("a", "other"), ("other", "a"), ("b", "other"), ("other", "kept")):
            await w.edge(source, target)
        begin = provider.http_client.begin_transaction

        async def counted(*args: object, **kwargs: object) -> str:
            w.begins.append(1)
            return await begin(*args, **kwargs)

        monkeypatch.setattr(provider.http_client, "begin_transaction", counted)
        yield w
    finally:
        await w.aql("FOR r IN records FILTER r.orgId == @org REMOVE r IN records", org=w.org)
        for name in (UNKNOWN, SECOND):
            if await provider.http_client.collection_exists(name):
                await _definitions(provider, "DELETE", f"/{name}?dropCollections=true")
        await provider.disconnect()


async def test_delete_single_record_removes_the_edges_of_a_collection_this_build_does_not_know(world: World) -> None:
    await world.delete("a")

    assert await world.records() == {"b", "other", "kept"}
    assert await world.edges() == {("b", "other"), ("other", "kept")}
    assert len(world.begins) == 2      # once more, with the collection declared

    await world.delete("b")

    assert await world.edges() == {("other", "kept")}
    assert len(world.begins) == 3      # remembered: no repeat


async def test_a_connectors_delete_of_one_record_finishes_at_once(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(processor_module, "is_soft_delete_enabled", AsyncMock(return_value=False))

    with for_org(world.org, job="test"):
        await _processor(world).on_record_deleted(world.key("a"))

    assert await world.records() == {"b", "other", "kept"}
    assert await world.edges() == {("b", "other"), ("other", "kept")}


async def test_a_cascade_delete_finishes_at_once(world: World) -> None:
    processor = _processor(world)

    with for_org(world.org, job="test"):
        result = await processor.on_records_deleted_cascade([world.key("a")], world.org, soft_delete=False)

    assert result["success"], result
    assert await world.records() == {"b", "other", "kept"}
    assert await world.edges() == {("b", "other"), ("other", "kept")}
    assert len(world.begins) == 2


async def test_delete_records_and_relations_finishes_at_once(world: World) -> None:
    with for_org(world.org, job="test"):
        await _processor(world).delete_records_and_relations(world.key("a"), hard_delete=True)

    assert await world.records() == {"b", "other", "kept"}
    assert await world.edges() == {("b", "other"), ("other", "kept")}
    assert len(world.begins) == 2


async def test_two_deletes_at_once_both_finish(world: World) -> None:
    await asyncio.gather(world.delete("a"), world.delete("b"))

    assert await world.records() == {"other", "kept"}
    assert await world.edges() == {("other", "kept")}


async def test_delete_nodes_and_edges_in_a_callers_transaction_does_the_same(world: World) -> None:
    await world.in_transaction(lambda tx: tx.delete_nodes_and_edges([world.key("a")], "records"))

    assert await world.records() == {"b", "other", "kept"}
    assert await world.edges() == {("b", "other"), ("other", "kept")}
    assert len(world.begins) == 2


async def test_another_error_is_not_repeated(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    await world.delete("b")
    world.begins.clear()
    execute = world.provider.http_client.execute_aql

    async def fails_there(query: str, bind_vars: dict | None = None, *args: object, **kwargs: object) -> list:
        if (bind_vars or {}).get("@edge_collection") == UNKNOWN:
            raise RuntimeError("the store answered something else")
        return await execute(query, bind_vars, *args, **kwargs)

    monkeypatch.setattr(world.provider.http_client, "execute_aql", fails_there)
    with pytest.raises(RuntimeError, match="Could not delete the edges"):
        await world.delete("a")

    assert len(world.begins) == 1
    monkeypatch.undo()
    assert "a" in await world.records()
    assert {("a", "other"), ("other", "a")} <= await world.edges()


async def test_collections_that_are_dropped_again_are_forgotten(world: World) -> None:
    await _definitions(world.provider, "POST", json={"collection": SECOND, "from": ["records"], "to": ["records"]})
    await world.delete("a")

    for name in (UNKNOWN, SECOND):
        await _definitions(world.provider, "DELETE", f"/{name}?dropCollections=true")
    await world.delete("b")

    assert await world.records() == {"other", "kept"}
