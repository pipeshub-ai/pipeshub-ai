"""Neo4j and ArangoDB stores for the real-store search suites: an oracle world written through the provider, cleared
before each load and after the test. The PostgreSQL suites build theirs in ``postgres/`` (each world in orgs of its own).

Each suite takes a ``Store``: ``load(world)`` writes an oracle world through the provider, ``org(o)`` is the id the
store holds for org ``o`` and ``scope(o)`` binds it."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from typing import TYPE_CHECKING, Protocol
from unittest.mock import AsyncMock, MagicMock

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from tests.integration.graph_db.test_people_filter_real_backends import (
    _clear_neo4j,
    _handles,
    _open_neo4j,
)
from tests.support import it_backends
from tests.unit.modules.retrieval.people_oracle import seed_into

ARANGO_DB = "title_matching_it"

EDGE_COLLECTIONS = (
    "entityRelations", "belongsTo", "userAppRelation", "permission", "orgAppRelation", "isOfType", "inheritPermissions",
    "nodeRelations", "mentionsEntity", "belongsToDepartment",
)


def _all_handles(world: World) -> list[str]:
    typed = {f"{'codeFiles' if r['recordType'] == 'CODE_FILE' else 'files'}/{i}" for i, r in world.records.items() if r.get("extension") is not None}
    collections = {f"apps/kb-{o}" for o in world.orgs}
    return sorted(set(_handles(world)) | typed | collections)


async def _clear_arango(provider: ArangoHTTPProvider, world: World) -> None:
    handles = _all_handles(world)
    for coll in EDGE_COLLECTIONS:
        await provider.http_client.execute_aql(
            f"FOR e IN {coll} FILTER e._from IN @h OR e._to IN @h REMOVE e IN {coll}", {"h": handles},
        )
    by_coll: dict[str, list[str]] = {}
    for handle in handles:
        coll, key = handle.split("/", 1)
        by_coll.setdefault(coll, []).append(key)
    for coll, keys in by_coll.items():
        await provider.http_client.execute_aql(f"FOR d IN {coll} FILTER d._key IN @k REMOVE d IN {coll}", {"k": keys})


if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    import pytest

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider
    from tests.unit.modules.retrieval.people_world import World


class Store(Protocol):
    provider: IGraphDBProvider

    async def load(self, world: World) -> None: ...

    async def clear(self, world: World) -> None: ...

    def org(self, org: str) -> str: ...

    def scope(self, org: str) -> contextlib.AbstractContextManager[object]: ...


async def _open_arango() -> ArangoHTTPProvider:
    config_service = MagicMock()
    config_service.get_config = AsyncMock(return_value={
        "url": it_backends.endpoint("ARANGO_IT_URL"), "username": "root",
        "password": os.environ.get("ARANGO_IT_PASSWORD", "ensure-it-pass"), "db": ARANGO_DB,
    })
    provider = ArangoHTTPProvider(logging.getLogger("title-matching-it"), config_service)
    if not await asyncio.wait_for(provider.connect(), timeout=60):
        raise ConnectionError("ArangoDB connect returned False")
    await provider.ensure_schema()
    return provider


class GraphStore:
    """``org(o)`` is ``o`` and ``scope(o)`` binds nothing: these stores take the world's ids as they are."""

    def __init__(self, kind: str, provider: Neo4jProvider | ArangoHTTPProvider, clear: Callable[[World], Awaitable[None]]) -> None:
        self.kind, self.provider, self._clear = kind, provider, clear
        self.loaded: list[World] = []

    async def load(self, world: World) -> None:
        await self._clear(world)
        await seed_into(self.provider, world)
        self.loaded.append(world)

    async def clear(self, world: World) -> None:
        await self._clear(world)

    def org(self, org: str) -> str:
        return org

    def scope(self, org: str) -> contextlib.AbstractContextManager[object]:
        return contextlib.nullcontext()


@contextlib.asynccontextmanager
async def open_store(kind: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[GraphStore]:
    if kind == "neo4j":
        provider = await _open_neo4j(monkeypatch)

        async def clear(w: World) -> None:
            await _clear_neo4j(provider, w)
            await provider.client.execute_query("MATCH (n) WHERE n.orgId IN $orgs DETACH DELETE n", parameters={"orgs": list(w.orgs)})
    else:
        provider = await _open_arango()

        async def clear(w: World) -> None:
            await _clear_arango(provider, w)

    store = GraphStore(kind, provider, clear)
    try:
        yield store
    finally:
        for world in store.loaded:
            await clear(world)
        await provider.disconnect()


__all__ = ["GraphStore", "Store", "_all_handles", "open_store"]
