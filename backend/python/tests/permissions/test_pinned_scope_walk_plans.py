"""The pinned read against the whole scope (``test_pinned_scope.py``) on the Neo4j walk's other plans, in a shard of its own.

``test_pinned_scope.py`` runs the corpus with each parent on the plan of a small one, unpaged. Here the Neo4j layer runs it again with
the set threshold at 0 and with the walk's statements bounded to pages of 3 and of 1 (``test_connector_walk_plans_real_neo4j.py``); the
read pinned to records climbs up by the other statement, so the two must still agree on each. Needs the throwaway stores of
`tests/integration/graph_permissions/docker-compose.yml`.
"""

from __future__ import annotations

import logging
import os
import random
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.common.inheritance_walk import WalkBounds

from .gen.proptest import random_world
from .layers import world_org
from .limit_reach import OrgOwnsItsApps
from .pinned_scope import WINDOW, dated
from .scenario import load_all
from .test_pinned_scope import corpus_findings

if TYPE_CHECKING:
    from .graph import Namespace
    from .model import World

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)


PLANS = [(j, b) for j in (None, 0) for b in (None, WalkBounds(frontier_chunk=2, child_page=3), WalkBounds(frontier_chunk=1, child_page=1))
         if (j, b) != (None, None)]


def _plan_id(join_min: int | None, bounds: WalkBounds | None) -> str:
    return f"join{'-default' if join_min is None else join_min}-{'default' if bounds is None else f'page{bounds.child_page}'}"


@pytest.mark.parametrize(("join_min", "bounds"), [pytest.param(j, b, id=_plan_id(j, b)) for j, b in PLANS])
async def test_a_pinned_read_is_the_whole_scope_cut_to_the_pinned_ids_on_every_neo4j_walk_plan(graph_layers, join_min, bounds) -> None:
    layers = [layer for layer in graph_layers if layer.name.startswith("neo4j")]
    assert layers
    provider = layers[0]._provider
    if join_min is not None:
        provider._walk_join_min = join_min
    if bounds is not None:
        provider._enumeration_bounds = bounds
    try:
        found = await corpus_findings(layers)
    finally:
        vars(provider).pop("_walk_join_min", None)
        vars(provider).pop("_enumeration_bounds", None)
    assert not found, "\n".join(found[:40])


GENERATED = int(os.environ.get("PERM_GEN_WORLDS", "12"))
SEED = int(os.environ.get("PERM_GEN_SEED", "7"))


async def test_every_neo4j_walk_plan_answers_as_the_default_plan_with_filters_and_dates(graph_layers) -> None:
    """The corpus and ``PERM_GEN_WORLDS`` generated worlds (``PERM_GEN_SEED``): for each viewer, every plan's search scope with no filter,
    a source window and one app at a time, and its dated rows per app, equal the default plan's."""
    stored = next(layer for layer in graph_layers if layer.name == "neo4j")
    layer = OrgOwnsItsApps(stored)
    provider = layer._provider
    rng = random.Random(SEED)
    worlds = [(s.id, s.final_world()) for s in load_all()]
    worlds += [(f"generated-{SEED}-{i}", random_world(random.Random(rng.getrandbits(32)))) for i in range(GENERATED)]
    shape = stored.shape
    stored.shape = lambda graph, shape=shape: dated(shape(graph))  # type: ignore[method-assign]
    found: list[str] = []
    try:
        for start in range(0, len(worlds), 20):
            chunk = worlds[start:start + 20]
            await layer.preload([w for _, w in chunk])
            try:
                for name, world in chunk:
                    found += await _plan_findings(provider, await layer._ns(world), world, name)
            finally:
                await layer.release([w for _, w in chunk])
    finally:
        stored.shape = shape  # type: ignore[method-assign]
    assert not found, "\n".join(found[:40])


async def _plan_findings(provider: object, ns: Namespace, world: World, name: str) -> list[str]:
    apps = [ns.id(n.id) for n in world.nodes if n.kind == "app"]
    variants: list[dict] = [{}, {"time_range": WINDOW}, *({"filters": {"apps": [a]}} for a in apps[:2])]
    out: list[str] = []
    with world_org(ns):
        for viewer in world.users():
            uid = ns.id(viewer)

            async def answers(uid: str = uid) -> list[object]:
                scopes = [await provider.get_accessible_virtual_record_ids(uid, ns.org, raise_on_error=True, **kw) for kw in variants]
                rows = [sorted((r.virtual_id, r.record_id, r.created, r.updated, r.origin) for r in await provider._get_virtual_ids_for_connector(
                    uid, ns.org, a, None, raise_on_error=True, with_dates=True)) for a in apps]
                return [*scopes, *rows]

            want = await answers()
            for join_min, bounds in PLANS:
                if join_min is not None:
                    provider._walk_join_min = join_min
                if bounds is not None:
                    provider._enumeration_bounds = bounds
                try:
                    got = await answers()
                finally:
                    vars(provider).pop("_walk_join_min", None)
                    vars(provider).pop("_enumeration_bounds", None)
                out += [f"{name} {viewer} plan {_plan_id(join_min, bounds)} answer {i}: {g} against the default plan's {w}"
                        for i, (g, w) in enumerate(zip(got, want, strict=True)) if g != w]
    return out
