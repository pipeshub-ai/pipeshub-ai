"""Limiting a connector to its creator (``accessLimit`` CREATOR) gives nobody anything: the creator keeps exactly what they read
before, everyone else reads nothing of it. Each generated world is read twice, without limits and with every app limited to
one of the world's users, half of them with ``APP_LEVEL`` stored beside the limit (as an earlier release wrote it), on the oracle, Neo4j and ArangoDB (PostgreSQL: ``graph_db/postgres/test_access_limit_nobody_gains_pg.py``).
The stores need the throwaway ones of `tests/integration/graph_permissions/docker-compose.yml`."""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

import pytest

from . import gen, oracle
from .graph import Namespace, compile_world
from .model import World
from .scenario import load_all

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

CHUNK = 25
Pair = tuple[World, World, str]  # the world without limits, the same one limited, and the creator


def pairs(kind: str) -> list[Pair]:
    if kind == "scenarios":
        worlds = [s.final_world() for s in load_all() if s.id == "RULE-L11"]
        creators = [(w, u) for w in worlds for u in w.users()]
    else:
        worlds = [w for seed in gen.seeds() for w in gen.generate(kind, seed, gen.world_count(), access_limits=False)]
        creators = [(w, w.users()[i % len(w.users())]) for i, w in enumerate(worlds)]
    out = []
    # A scenario is read with and without the stale model; a generated world with one of the two.
    stale = [(w, u, s) for w, u in creators for s in (False, True)] if kind == "scenarios" else [
        (w, u, i % 2 == 1) for i, (w, u) in enumerate(creators)]
    for world, creator, stored_open in stale:
        apps = [n for n in world.nodes if n.kind == "app"]
        base = limited = world
        for a in apps:
            # No connector the licence limits is app-level before the limit (``permission_sync_gate``).
            own = None if a.model == "APP_LEVEL" else a.model
            base = base.with_node(replace(a, created_by=creator, model=own))
            limited = limited.with_node(replace(
                a, created_by=creator, access_limit="CREATOR", model="APP_LEVEL" if stored_open else own))
        out.append((base, limited, creator))
    return out


KINDS = ["scenarios", *sorted(gen.GENERATORS)]


async def gain_findings(kind: str, admitted: Callable[[World, str, list[str]], Awaitable[set[str]]],
                        chunk: list[Pair], start: int = 0) -> tuple[list[str], int]:
    """Every read the limit gave or wrongly took, and how many nodes creators read: with none, nothing was checked."""
    found: list[str] = []
    kept = 0
    for i, (base, limited, creator) in enumerate(chunk, start):
        asked = [n.id for n in base.nodes]
        apps = {n.id for n in base.nodes if n.kind == "app"}
        unattached = {n.id for n in base.nodes if n.kind != "app" and n.connector not in apps}  # uploads of no connector: never limited
        for viewer in base.users():
            before, after = await admitted(base, viewer, asked), await admitted(limited, viewer, asked)
            want = before if viewer == creator else before & unattached
            kept += len(want - unattached)
            if after - before:
                found.append(f"{kind}-{i} {viewer}: gained {sorted(after - before)}")
            if after != want:
                found.append(f"{kind}-{i} {viewer} (creator {creator}): reads {sorted(after)}, not {sorted(want)}")
    return found, kept


async def _oracle(world: World, viewer: str, asked: list[str]) -> set[str]:
    ns = Namespace("g")
    found = oracle.admitted(compile_world(world, "g"), ns.id(viewer), ns.org, [ns.id(n) for n in asked])
    return {ns.local(n) for n, v in found.items() if v.admitted}


@pytest.mark.parametrize("kind", KINDS)
async def test_on_the_oracle_the_limit_gives_nobody_anything(kind: str) -> None:
    found, kept = await gain_findings(kind, _oracle, pairs(kind))
    assert kept, "no creator read anything: nothing was checked"
    assert not found, "\n".join(found[:40])


@pytest.mark.integration
@pytest.mark.timeout(3600)
@pytest.mark.parametrize("kind", KINDS)
async def test_on_each_store_the_limit_gives_nobody_anything(graph_layers, kind: str) -> None:
    todo = pairs(kind)
    for layer in graph_layers:
        found: list[str] = []
        kept = 0
        for start in range(0, len(todo), CHUNK):
            chunk = todo[start:start + CHUNK]
            worlds = [w for base, limited, _ in chunk for w in (base, limited)]
            await layer.preload(worlds)
            bad, read = await gain_findings(kind, layer.admitted, chunk, start)
            found, kept = found + bad, kept + read
            await layer.release(worlds)
        assert kept, f"{layer.name}: no creator read anything: nothing was checked"
        assert not found, f"{layer.name}\n" + "\n".join(found[:40])
