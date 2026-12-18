"""A search pinned to given virtual record ids reads access only for those ids, and answers exactly the whole scope cut to them, on Neo4j and ArangoDB.

Every scenario's final world (direct, group, role, team and organisation grants, inheritance to any depth, access rules, apps that open
everything, collections, gated and limited connectors, linked accounts, deleted, unindexed and placeholder records, records that share a
virtual record id) is loaded with a source creation time on each record. For each viewer, with no filter, a source window, one connector
at a time and an excluded connector: random subsets of the world's virtual record ids, with one no record carries, read pinned must equal
the unpinned read cut to them (``pinned_scope``). Needs the throwaway stores of `tests/integration/graph_permissions/docker-compose.yml`.
(PostgreSQL: ``tests/integration/graph_db/postgres/test_pinned_scope_pg.py``.)
"""

from __future__ import annotations

import logging
import random
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from app.services.cache.accessible_records_cache import AccessibleRecordsCache
from tests.unit.services.cache.test_accessible_records_cache import FakeRedis

from .layers import GraphCheckLayer, world_org
from .pinned_scope import WINDOW, dated, pinned_findings
from .scenario import load_all

if TYPE_CHECKING:
    from .graph import Namespace
    from .model import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)


def variants_of(world: World, ns: Namespace) -> list[dict]:
    apps = [ns.id(n.id) for n in world.nodes if n.kind == "app"]
    out: list[dict] = [{}, {"time_range": WINDOW}]
    out += [{"filters": {"apps": [a]}} for a in apps[:2]]
    if apps:
        out.append({"exclude_app_ids": frozenset(apps[:1])})
    return out


async def world_findings(layer: GraphCheckLayer, world: World, rng: random.Random, label: str) -> list[str]:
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
    for layer in layers:
        shape = layer.shape
        layer.shape = lambda graph, shape=shape: dated(shape(graph))  # type: ignore[method-assign]
        worlds = [s.final_world() for s in scenarios]
        try:
            await layer.preload(worlds)
            for i, s in enumerate(scenarios):
                found += await world_findings(layer, worlds[i], random.Random(i), s.id)
        finally:
            await layer.release(worlds)
            layer.shape = shape  # type: ignore[method-assign]
    return found


async def test_a_pinned_read_is_the_whole_scope_cut_to_the_pinned_ids(graph_layers) -> None:
    found = await corpus_findings(graph_layers)
    assert not found, "\n".join(found[:40])


async def test_a_pinned_read_through_source_accounts_is_the_whole_scope_cut_to_the_pinned_ids(account_layers) -> None:
    found = await corpus_findings(account_layers)
    assert not found, "\n".join(found[:40])


async def test_a_pinned_read_on_neo4j_with_the_cache_warm_answers_live_and_never_asks_the_cache(graph_layers) -> None:
    """With the accessible-records cache on and warm, a pinned read equals the whole scope cut to its ids and sends the cache no command."""
    layer = next(x for x in graph_layers if x.name == "neo4j")
    provider = layer._provider
    kept = provider.accessible_records_cache
    redis = FakeRedis()
    provider.accessible_records_cache = AccessibleRecordsCache(MagicMock(), redis, 300, True)
    scenarios = load_all()[:40]
    worlds = [s.final_world() for s in scenarios]
    try:
        await layer.preload(worlds)
        found: list[str] = []
        for i, world in enumerate(worlds):
            ns = await layer._ns(world)
            universe = sorted({ns.id(n.vrid or f"v-{n.id}") for n in world.nodes if n.kind == "record"})
            with world_org(ns):
                for viewer in world.users():
                    whole = await provider.get_accessible_virtual_record_ids(ns.id(viewer), ns.org, raise_on_error=True)
                    asked = len(redis.calls)
                    got = await provider.get_accessible_virtual_record_ids(ns.id(viewer), ns.org, raise_on_error=True, virtual_record_ids=universe)
                    if got != whole:
                        found.append(f"{scenarios[i].id} {viewer}: pinned {sorted(got.items())} whole {sorted(whole.items())}")
                    if len(redis.calls) != asked:
                        found.append(f"{scenarios[i].id} {viewer}: the pinned read used the cache {redis.calls[asked:]}")
        assert redis.strings or redis.hashes, "the unpinned reads never wrote the cache: the test proves nothing"
        assert not found, "\n".join(found[:40])
    finally:
        provider.accessible_records_cache = kept
        await layer.release(worlds)
