"""ArangoDB: the graph lists an edge collection this code does not know (another release ran on the database: a rolling
update or a rollback). Deleting a pushed item must still remove it, and that collection's edges to it, at once."""
from __future__ import annotations

import asyncio
import logging
import os
from typing import TYPE_CHECKING, Any

import pytest

from app.config.constants.arangodb import CollectionNames as C
from app.config.constants.arangodb import GraphNames
from app.connectors.sources.custom_source.model import DeleteTarget
from tests.integration.graph_db.test_custom_source_writer import (
    Source,
    answers,
    box,
    doc,
)
from tests.integration.real_graph import connect_arango

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]

UNKNOWN = "edgesOfANewerRelease"


async def aql(s: Source, query: str, **bind: object) -> list:
    return await s.provider.http_client.execute_aql(query, bind)


def node(s: Source, external_id: str) -> str:
    return f"{C.RECORDS.value}/{s.id('item', external_id)}"


async def edges(s: Source) -> set[tuple[str, str]]:
    found = await aql(s, "FOR e IN @@edges FILTER e.orgId == @org RETURN [e.source, e.target]",
                      **{"@edges": UNKNOWN, "org": s.org})
    return {tuple(pair) for pair in found}


async def definition(provider: Any, method: str, path: str = "", **kwargs: object) -> int:  # noqa: ANN401
    client = provider.http_client
    session = await client._get_session()
    url = f"{client.base_url}/_db/{client.database}/_api/gharial/{GraphNames.KNOWLEDGE_GRAPH.value}/edge{path}"
    async with session.request(method, url, **kwargs) as response:
        return response.status


def tries(s: Source, monkeypatch: pytest.MonkeyPatch, fail: Exception | None = None) -> list[str]:
    """Every removal of edges from the unknown collection that is tried; ``fail`` is raised in its place."""
    found: list[str] = []
    execute = s.provider.http_client.execute_aql

    async def counted(query: str, bind_vars: dict | None = None, *args: object, **kwargs: object) -> list:
        if (bind_vars or {}).get("@edge_collection") == UNKNOWN:
            found.append(kwargs.get("txn_id"))
            if fail is not None:
                raise fail
        return await execute(query, bind_vars, *args, **kwargs)

    monkeypatch.setattr(s.provider.http_client, "execute_aql", counted)
    return found


@pytest.fixture
async def s() -> AsyncIterator[Source]:
    # A database of its own: the graph definition is shared by everything in one database.
    provider = await connect_arango(
        logging.getLogger("delete-unknown-edges-it"), os.environ.get("UNKNOWN_EDGES_IT_DB", "source_delete_edges_it"))
    source = Source(provider)
    await source.seed()
    try:
        assert await definition(provider, "POST", json={"collection": UNKNOWN, "from": [C.RECORDS.value],
                                                        "to": [C.RECORDS.value]}) in (201, 202)
        await source.writer.apply(source.ctx, [box("box"), *(doc(n, "ann") for n in ("doc", "second", "other", "kept"))])
        for a, b in (("doc", "other"), ("other", "doc"), ("second", "other"), ("other", "kept")):
            await aql(source, "INSERT {_from: @from, _to: @to, orgId: @org, source: @a, target: @b} INTO @@edges",
                      **{"from": node(source, a), "to": node(source, b), "org": source.org, "a": a, "b": b,
                         "@edges": UNKNOWN})
        yield source
    finally:
        await definition(provider, "DELETE", f"/{UNKNOWN}?dropCollections=true")
        await source.clean()
        await provider.disconnect()


async def delete(s: Source, name: str) -> str | None:
    return answers(await s.writer.delete(s.ctx, [DeleteTarget("item", name, 2)]))[0][3]


async def left(s: Source, name: str) -> list:
    """What still names a deleted item: its readers, its document, and edges of the unknown collection."""
    dangling = await aql(s, "FOR e IN @@edges FILTER e._from == @id OR e._to == @id RETURN e._key",
                         **{"@edges": UNKNOWN, "id": node(s, name)})
    return [*await s.who(name), *([] if await s.record(name) is None else ["record"]), *dangling]


async def stays(s: Source, *names: str) -> None:
    for name in names:
        assert await s.who(name) == {"ann"}, name
        assert await s.record(name) is not None, name


async def test_a_delete_removes_the_item_and_the_unknown_edges_to_it(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    tried = tries(s, monkeypatch)

    assert await delete(s, "doc") is None

    assert await left(s, "doc") == []
    assert await edges(s) == {("second", "other"), ("other", "kept")}
    await stays(s, "second", "other", "kept")
    assert len(tried) == 2 and len(set(tried)) == 2      # once more, in a new transaction

    tried.clear()
    assert await delete(s, "second") is None
    assert len(tried) == 1      # remembered
    assert await left(s, "second") == []
    assert await edges(s) == {("other", "kept")}


async def test_two_deletes_at_once_both_finish(s: Source) -> None:
    assert await asyncio.gather(delete(s, "doc"), delete(s, "second")) == [None, None]

    assert await left(s, "doc") == await left(s, "second") == []
    assert await edges(s) == {("other", "kept")}
    await stays(s, "other", "kept")


async def test_another_error_is_not_repeated(s: Source, monkeypatch: pytest.MonkeyPatch) -> None:
    assert await delete(s, "second") is None      # the collection is remembered, so this delete's first try declares it
    tried = tries(s, monkeypatch, fail=RuntimeError("the store answered something else"))

    assert await delete(s, "doc") == "not_processed"

    assert len(tried) == 1
    await stays(s, "doc", "other", "kept")
    assert await edges(s) == {("doc", "other"), ("other", "doc"), ("other", "kept")}
