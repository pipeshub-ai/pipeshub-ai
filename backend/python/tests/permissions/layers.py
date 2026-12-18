"""Graph-check access layers: load a world into a real store and ask `check_access`.

Reuses `tests/integration/graph_permissions/loaders.py` for the raw inserts and
the provider fixtures of that harness. Worlds are loaded once, side by side
under different id prefixes, so a whole corpus costs one load per backend.
"""

from __future__ import annotations

import itertools
import uuid
from collections.abc import Awaitable, Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

import aiohttp
from neo4j import AsyncGraphDatabase

from app.core import org_context
from app.core.org_context import OrgContext, for_org
from tests.integration.graph_permissions.loaders import (
    EDGE_TARGETS,
    NODE_TARGETS,
    arango_shape,
    load_into_arango,
    load_into_neo4j,
)

from .graph import VARIANTS, Graph, Namespace, compile_world

# Several processes (pytest-xdist workers, two runs) may share a store: a prefix carries this process's token, so no release deletes another's.
_RUN = uuid.uuid4().hex[:6]

if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from .model import World

KNOWN_RULES = (None, "OPEN", "STRICT", "RESTRICTED", "PARENT_AND_GRANT")
KNOWN_LIMITS = (None, "CREATOR", "ORG")  # App.accessLimit as Arango's app schema takes it; it refuses any other value
# The permission-type values Arango's edge schema accepts (schema/arango/edges.py); ANYONE is not one of them.
ARANGO_GRANT_TYPES = {None, "USER", "GROUP", "DOMAIN", "TEAM", "ORG", "ROLE", "ORGANIZATION"}
LoadFn = Callable[[list, list], Awaitable[None]]
UnloadFn = Callable[[list[str]], Awaitable[None]]


def arango_graph(graph: Graph) -> Graph:
    """The graph as Arango stores it: also without a node whose accessRule is unknown, an app whose accessLimit its schema
    refuses, and a permission edge whose type its edge schema rejects."""
    nodes, edges = arango_shape(graph["nodes"], graph["edges"])
    bad = {n["id"] for n in nodes if n["props"].get("accessRule") not in KNOWN_RULES
           or (n["kind"] == "App" and n["props"].get("accessLimit") not in KNOWN_LIMITS)}
    return {
        "nodes": [n for n in nodes if n["id"] not in bad],
        "edges": [e for e in edges if e["from"] not in bad and e["to"] not in bad
                  and not (e["type"] == "PERMISSION" and e["props"].get("type") not in ARANGO_GRANT_TYPES)],
    }


def world_org(ns: Namespace) -> AbstractContextManager[OrgContext]:
    """The world's org bound, as the request of one of its viewers binds it: every provider call of the layers runs inside it."""
    return for_org(ns.org, job="permission-conformance")


@contextmanager
def as_org(org_id: str) -> Iterator[OrgContext]:
    """Another org's own job, for a probe that it cannot read this org's data: its org bound in place of the test's."""
    token = org_context.push(None)
    try:
        with for_org(org_id, job="permission-conformance") as ctx:
            yield ctx
    finally:
        org_context.pop(token)


def _same(graph: Graph) -> Graph:
    return graph


class GraphCheckLayer:
    """`check_access` of a live provider (Neo4j or Arango) as an access layer."""

    def __init__(self, name: str, provider: object, load: LoadFn, unload: UnloadFn, narrow: bool, *, variant: str = "") -> None:
        self.name = f"{name}+{variant}" if variant else name
        self._variant = variant
        self._provider = provider
        self._load = load
        self._unload = unload
        self._narrow = narrow
        self._prefix: dict[World, str] = {}
        self._counter = itertools.count()  # never reused, so a released prefix cannot collide with a later load

    def shape(self, graph: Graph) -> Graph:
        """The graph as this store keeps it, in the layer's ``variant`` (`graph.VARIANTS`)."""
        graph = VARIANTS[self._variant](graph)
        return arango_graph(graph) if self._narrow else _same(graph)

    def _compiled(self, world: World) -> Graph:
        return self.shape(compile_world(world, self._prefix[world]))

    async def preload(self, worlds: Iterable[World]) -> None:
        """Load every not yet loaded world in one batch."""
        fresh = [w for w in dict.fromkeys(worlds) if w not in self._prefix]
        for w in fresh:
            # the layers of one store share it in a module: a prefix of each variant's own keeps the copies of a world apart
            self._prefix[w] = f"{self._variant[:2] or 'w'}{_RUN}{next(self._counter)}"
        nodes = [n for w in fresh for n in self._compiled(w)["nodes"]]
        edges = [e for w in fresh for e in self._compiled(w)["edges"]]
        if nodes:
            await self._load(nodes, edges)

    async def release(self, worlds: Iterable[World]) -> None:
        """Delete the worlds from the store. A store larger than the engine's page cache slows every query,
        so long runs load and release in chunks."""
        gone = [w for w in dict.fromkeys(worlds) if w in self._prefix]
        if gone:
            # forgotten only once deleted: a delete cut short leaves records that a later release must still find
            await self._unload([f"{self._prefix[w]}-" for w in gone])
            for w in gone:
                del self._prefix[w]

    async def _ns(self, world: World) -> Namespace:
        if world not in self._prefix:
            await self.preload([world])
        return Namespace(self._prefix[world])

    async def admitted(self, world: World, viewer: str, node_ids: list[str]) -> set[str]:
        ns = await self._ns(world)
        with world_org(ns):
            found = await self._provider.check_access(  # type: ignore[attr-defined]
                ns.id(viewer), ns.org, node_ids=[ns.id(n) for n in node_ids])
        # A placeholder stub is navigable, not readable content: check_access lists it among the reachable ids but not as access
        return {ns.local(n) for n in found.node_ids if n not in found.placeholder_ids}

    async def cited(
        self, world: World, viewer: str, vrids: list[str], indexed_only: bool
    ) -> dict[str, str | None]:
        ns = await self._ns(world)
        stored = [ns.id(v) for v in vrids]
        with world_org(ns):
            found = await self._provider.check_access(  # type: ignore[attr-defined]
                ns.id(viewer), ns.org, virtual_record_ids=stored, indexed_only=indexed_only)
        by_vrid = found.records_by_vrid
        return {v: (None if by_vrid.get(s) is None else ns.local(by_vrid[s])) for v, s in zip(vrids, stored, strict=True)}


def neo4j_layer(provider: object, settings: dict, *, variant: str = "") -> GraphCheckLayer:
    async def load(nodes: list, edges: list) -> None:
        await load_into_neo4j(settings, nodes, edges)

    async def unload(prefixes: list[str]) -> None:
        driver = AsyncGraphDatabase.driver(settings["uri"], auth=(settings["username"], settings["password"]))
        try:
            async with driver.session(database=settings["database"]) as session:
                await session.run(
                    "MATCH (n) WHERE any(p IN $prefixes WHERE n.id STARTS WITH p) DETACH DELETE n", prefixes=prefixes)
        finally:
            await driver.close()

    return GraphCheckLayer("neo4j", provider, load, unload, narrow=False, variant=variant)


_ARANGO_UNLOAD_BATCH = 5000


def arango_layer(provider: object, settings: dict, *, variant: str = "") -> GraphCheckLayer:
    async def load(nodes: list, edges: list) -> None:
        await load_into_arango(settings, nodes, edges)

    async def unload(prefixes: list[str]) -> None:
        base, db = settings["url"].rstrip("/"), settings["db"]
        auth = aiohttp.BasicAuth(settings["username"], settings["password"])
        match = "LENGTH(FOR p IN @prefixes FILTER STARTS_WITH({key}, p) LIMIT 1 RETURN 1) > 0"
        async with aiohttp.ClientSession(auth=auth) as session:
            for collection, key in [*((c, "d._key") for c in NODE_TARGETS.values()),
                                    *((c, "PARSE_IDENTIFIER(d._from).key") for c in [*EDGE_TARGETS.values(), "recordLinks"])]:
                # One REMOVE over a large world exceeds ArangoDB's per-query memory limit, so remove in batches.
                query = (f"FOR d IN {collection} FILTER {match.format(key=key)} "
                         f"LIMIT {_ARANGO_UNLOAD_BATCH} REMOVE d IN {collection} RETURN 1")
                while True:
                    async with session.post(f"{base}/_db/{db}/_api/cursor",
                                            json={"query": query, "bindVars": {"prefixes": prefixes},
                                                  "count": True, "batchSize": _ARANGO_UNLOAD_BATCH}) as resp:
                        if resp.status == 404:  # the edge collection was never created
                            break
                        if resp.status not in (200, 201):
                            raise RuntimeError(f"unload from {collection} failed: {resp.status} {await resp.text()}")
                        if (await resp.json())["count"] < _ARANGO_UNLOAD_BATCH:
                            break

    return GraphCheckLayer("arango", provider, load, unload, narrow=True, variant=variant)
