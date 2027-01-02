"""A search pinned to given virtual record ids reads access only for those ids, and answers exactly the whole scope cut to them, on Neo4j and ArangoDB.

Every scenario's final world (direct, group, role, team and organisation grants, inheritance to any depth, access rules, apps that open
everything, collections, gated and limited connectors, linked accounts, deleted, unindexed and placeholder records, records that share a
virtual record id) is loaded with a source creation time on each record. For each viewer, with no filter, a source window, one connector
at a time and an excluded connector: random subsets of the world's virtual record ids, with one no record carries, read pinned must equal
the unpinned read cut to them (``pinned_scope``). Each world's organisation holds the edge to its apps, as an install writes it: a
provider whose search starts from the apps the organisation owns reads nothing without it, and nothing equals nothing. Needs the throwaway stores of `tests/integration/graph_permissions/docker-compose.yml`.
(PostgreSQL: ``tests/integration/graph_db/postgres/test_pinned_scope_pg.py``.)
"""

from __future__ import annotations

import logging
import random
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.config.constants.arangodb import Connectors
from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from app.services.graph_db.neo4j.neo4j_provider import _CYPHER_APP_MEMBER, Neo4jProvider
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from .layers import GraphCheckLayer, world_org
from .limit_reach import OrgOwnsItsApps
from .model import Node, Parent, WorldBuilder
from .pinned_scope import WINDOW, dated, pinned_findings, subsets
from .scenario import load_all

if TYPE_CHECKING:
    from .graph import Namespace
    from .model import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)


# How many viewers of the corpus must find something in a connector, on each store (554 do): far fewer means the worlds are not read at all.
_VIEWERS_WITH_A_CONNECTOR_RECORD = 400


def variants_of(world: World, ns: Namespace) -> list[dict]:
    apps = [ns.id(n.id) for n in world.nodes if n.kind == "app"]
    out: list[dict] = [{}, {"time_range": WINDOW}]
    out += [{"filters": {"apps": [a]}} for a in apps[:2]]
    if apps:
        out.append({"exclude_app_ids": frozenset(apps[:1])})
    return out


async def connector_viewers(layer: OrgOwnsItsApps, world: World) -> int:
    """How many viewers of the world the unpinned read gives a record of a connector (an app that is no Collection)."""
    ns = await layer._ns(world)
    apps = {n.id for n in world.nodes if n.kind == "app" and n.app_type != Connectors.KNOWLEDGE_BASE.value}
    of_a_connector = {ns.id(n.id) for n in world.nodes if n.kind == "record" and n.connector in apps}
    with world_org(ns):
        scopes = [await layer._provider.get_accessible_virtual_record_ids(ns.id(v), ns.org, raise_on_error=True) for v in world.users()]
    return sum(not of_a_connector.isdisjoint(scope.values()) for scope in scopes)


async def world_findings(layer: OrgOwnsItsApps, world: World, rng: random.Random, label: str) -> list[str]:
    ns = await layer._ns(world)
    universe = sorted({ns.id(n.vrid or f"v-{n.id}") for n in world.nodes if n.kind == "record"})
    provider = layer._provider
    found: list[str] = []
    with world_org(ns):
        for viewer in world.users():
            async def read(viewer: str = viewer, **kw: object) -> dict[str, str]:
                return await provider.get_accessible_virtual_record_ids(ns.id(viewer), ns.org, raise_on_error=True, **kw)
            found += await pinned_findings(read, universe, variants_of(world, ns), rng, label=f"{layer.name} {label} {viewer}",
                                           unknown=ns.id("no-such-vrid"))
    return found


async def corpus_findings(layers: list[GraphCheckLayer]) -> list[str]:
    scenarios = load_all()
    found: list[str] = []
    for stored in layers:
        shape = stored.shape
        stored.shape = lambda graph, shape=shape: dated(shape(graph))  # type: ignore[method-assign]
        layer = OrgOwnsItsApps(stored)
        worlds = [s.final_world() for s in scenarios]
        try:
            await layer.preload(worlds)
            readers = 0
            for i, s in enumerate(scenarios):
                found += await world_findings(layer, worlds[i], random.Random(i), s.id)
                readers += await connector_viewers(layer, worlds[i])
            if readers < _VIEWERS_WITH_A_CONNECTOR_RECORD:
                found.append(f"{layer.name}: only {readers} viewers of the corpus read a connector's record: the comparison proves nothing")
        finally:
            await layer.release(worlds)
            stored.shape = shape  # type: ignore[method-assign]
    return found


async def test_a_pinned_read_is_the_whole_scope_cut_to_the_pinned_ids(graph_layers) -> None:
    found = await corpus_findings(graph_layers)
    assert not found, "\n".join(found[:40])


async def test_a_pinned_read_through_source_accounts_is_the_whole_scope_cut_to_the_pinned_ids(account_layers) -> None:
    found = await corpus_findings(account_layers)
    assert not found, "\n".join(found[:40])


def mixed_world() -> World:
    """An app that opens every record: ``f`` only BELONGS_TO it (the walk never reaches it; a whole read of the app does), ``g`` inherits
    from it (the walk reaches it)."""
    b = WorldBuilder()
    b.principal("u")
    b.node(Node("A", "app", model="APP_LEVEL"))
    b.node(Node("f", "record", connector="A", rule="RESTRICTED", belongs=("A",)))
    b.node(Node("g", "record", connector="A", parents=(Parent("A"),), inherits=("A",)))
    b.gate("u", "A")
    return b.build()


def _clear(redis: FakeRedis) -> None:
    redis.strings.clear()
    redis.hashes.clear()
    redis.expires.clear()


async def cached_findings(layer: OrgOwnsItsApps, worlds: list[World], names: list[str]) -> list[str]:
    """Each viewer's pinned reads with the accessible-records cache on, cold then warm, against the unpinned read (which fills it). A cold
    pinned read writes nothing; a warm one is answered from the cache, with no statement that reads records by virtual record id, but for
    an app-level connector, which is never cached and is read live. A provider with a search of its own reads live, cache or not: its cold,
    warm and unpinned reads agree all the same, and none of them writes the cache."""
    provider = layer._provider
    redis = FakeRedis()
    cached = hasattr(provider, "accessible_records_cache")     # Neo4j holds the cache; ArangoDB reads live either way
    kept = provider.accessible_records_cache if cached else None
    if cached:
        provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), redis, 300, True)
    from_cache = cached and type(provider).get_accessible_virtual_record_ids is Neo4jProvider.get_accessible_virtual_record_ids
    pinned_statements: list[str] = []
    client = getattr(provider, "client", None)
    run = client.execute_query if cached else None
    if cached:
        async def spy(query: str, *a: object, **kw: object) -> object:
            # An app-level connector is read live, never cached (its member arm is in the statement): only the other reads by virtual
            # record id would mean a warm cache was not used.
            if "$vrids" in query and _CYPHER_APP_MEMBER not in query:
                pinned_statements.append(query)
            return await run(query, *a, **kw)
        client.execute_query = spy
    found: list[str] = []
    try:
        await layer.preload(worlds)
        for world, name in zip(worlds, names, strict=True):
            ns = await layer._ns(world)
            universe = sorted({ns.id(n.vrid or f"v-{n.id}") for n in world.nodes if n.kind == "record"})
            rng = random.Random(name)
            with world_org(ns):
                for viewer in world.users():
                    async def read(viewer: str = viewer, ns: Namespace = ns, **kw: object) -> dict[str, str]:
                        return await provider.get_accessible_virtual_record_ids(ns.id(viewer), ns.org, raise_on_error=True, **kw)
                    picks = subsets(universe, rng)
                    _clear(redis)
                    cold = [await read(virtual_record_ids=w) for w in picks]
                    if redis.strings or redis.hashes:
                        found.append(f"{layer.name} {name} {viewer}: a cold pinned read wrote the cache")
                    whole = await read()
                    pinned_statements.clear()
                    warm = [await read(virtual_record_ids=w) for w in picks]
                    if not from_cache and (redis.strings or redis.hashes):
                        found.append(f"{layer.name} {name} {viewer}: a provider that reads live wrote the cache")
                    if from_cache and whole and pinned_statements:
                        found.append(f"{layer.name} {name} {viewer}: a warm pinned read read records ({len(pinned_statements)} statements)")
                    for w, c, h in zip(picks, cold, warm, strict=True):
                        want = {v: whole[v] for v in w if v in whole}
                        if c != want or h != want:
                            found.append(f"{layer.name} {name} {viewer} pinned {w}: cold {sorted(c.items())} warm {sorted(h.items())} "
                                         f"want {sorted(want.items())}")
    finally:
        if cached:
            provider.accessible_records_cache = kept
            client.execute_query = run
        await layer.release(worlds)
    return found


async def test_a_pinned_read_with_the_cache_on_is_the_cached_scope_cut_to_the_pinned_ids(graph_layers) -> None:
    """The whole corpus, cache on: cold (what would fill the cache, read for the pinned ids, and nothing written) and warm (the cached map
    cut to them, no record read), each equal to the unpinned read cut to the pinned ids."""
    scenarios = load_all()
    found: list[str] = []
    for layer in map(OrgOwnsItsApps, graph_layers):
        found += await cached_findings(layer, [s.final_world() for s in scenarios], [s.id for s in scenarios])
    assert not found, "\n".join(found[:40])


async def test_a_pin_of_a_record_only_the_whole_app_read_reaches_and_one_the_walk_reaches(graph_layers) -> None:
    """Cache off, the unpinned read walks (and leaves ``f`` out); cache on, it reads the app whole (and keeps it). A pin of both answers
    what the unpinned read answers in each configuration, cold and warm."""
    world = mixed_world()
    found: list[str] = []
    for layer in map(OrgOwnsItsApps, graph_layers):
        await layer.preload([world])
        found += await world_findings(layer, world, random.Random(0), "mixed")
        ns = await layer._ns(world)
        with world_org(ns):
            plain = await layer._provider.get_accessible_virtual_record_ids(ns.id("u"), ns.org, raise_on_error=True)
        if ns.id("v-g") not in plain:
            found.append(f"{layer.name}: the walk-reached record is missing from the unpinned read {plain}")
        await layer.release([world])
        found += await cached_findings(layer, [world], ["mixed"])
    assert not found, "\n".join(found[:40])


def climbing_world() -> World:
    """What stops a climb, and what must not. ``u`` passes the gate of ``A`` and is granted ``open`` and ``shut``; the rest is by the hops:
    ``under_shut`` climbs to ``shut``, a seed itself, and ``under_barred`` and ``under_gone`` meet a node nothing passes below; ``apart``
    inherits from ``open`` and is filed nowhere; ``both`` and ``deep`` have a barred parent first and a good one beside it."""
    b = WorldBuilder()
    b.principal("u")
    b.node(Node("A", "app"))
    for name, rule in (("open", "OPEN"), ("shut", "RESTRICTED"), ("barred", "RESTRICTED"), ("gone", "OPEN")):
        b.node(Node(name, "record", connector="A", rule=rule, parents=(Parent("A"),), inherits=("A",), deleted=name == "gone"))
    for name, above in (("under_open", ("open",)), ("under_shut", ("shut",)), ("under_barred", ("barred",)), ("under_gone", ("gone",)),
                        ("both", ("barred", "open")), ("deep", ("under_barred", "both"))):
        b.node(Node(name, "record", connector="A", rule="STRICT", parents=tuple(Parent(p) for p in above), inherits=above))
    b.node(Node("apart", "record", connector="A", rule="OPEN", inherits=("open",)))
    b.gate("u", "A")
    b.grant("u", "open")
    b.grant("u", "shut")
    return b.build()


async def test_a_pin_climbs_past_no_barred_node_and_loses_no_good_route(graph_layers) -> None:
    """A pinned read leaves out what hangs only below a restricted or deleted node, and nothing the access check admits."""
    world = climbing_world()
    records = [n.id for n in world.nodes if n.kind == "record"]
    found: list[str] = []
    for layer in map(OrgOwnsItsApps, graph_layers):
        await layer.preload([world])
        found += await world_findings(layer, world, random.Random(0), "climbing")
        ns = await layer._ns(world)
        with world_org(ns):
            pinned = await layer._provider.get_accessible_virtual_record_ids(
                ns.id("u"), ns.org, raise_on_error=True, virtual_record_ids=[ns.id(f"v-{r}") for r in records])
        got = {ns.local(r) for r in pinned.values()}
        admitted = await layer.admitted(world, "u", records)
        if not {"open", "shut", "under_open", "under_shut", "both", "deep"} <= admitted <= got:
            found.append(f"{layer.name}: pinned {sorted(got)}, check_access admits {sorted(admitted)}")
        if got & {"barred", "gone", "under_barred", "under_gone", "apart"}:
            found.append(f"{layer.name}: the pin climbed past a node nothing passes below: {sorted(got)}")
        await layer.release([world])
    assert not found, "\n".join(found[:40])
