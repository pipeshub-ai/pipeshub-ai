"""`closure_step` on the real stores, Neo4j and ArangoDB together: on trees far deeper than one level (40 folders, groups chained 5 deep),
its projection equals the per-level `nodes` walk and the in-memory graph of the same world; one call returns the whole ancestry (so a deep
record costs one round trip); another organisation's node is never returned, even hung into the chain; and a KB opens by its type alone."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.services.permissions.projector import ScopeProjector

from . import mutations
from .layers import world_org
from .model import Node, Parent, WorldBuilder
from .runner import OracleLayer
from .stamp_world import stamp_graph
from .test_adversarial_parity import DRIVE_CHANGES, KB_CHANGES, deep_drive, deep_kb

pytestmark = [pytest.mark.integration, pytest.mark.timeout(1800)]


class NodesOnly:
    """The stamp graph without `closure_step`: the projector falls back to one `nodes` read per level (the pre-SP walk)."""

    def __init__(self, view) -> None:
        self._v = view

    async def app(self, org, app):  # noqa: ANN201
        return await self._v.app(org, app)

    async def nodes(self, org, ids):  # noqa: ANN201
        return await self._v.nodes(org, ids)


def very_deep():  # noqa: ANN201
    """40 folders deep, a direct share at 17, a broken inheritance at 23, a second parent at 31, groups chained 5 deep, and a foreign org
    node hung into the chain."""
    b = WorldBuilder()
    for p in ("ann", "bob", "cat"):
        b.principal(p)
    b.principal("g:all", "group")
    b.node(Node("app", "app", app_type="SHAREPOINT_ONLINE"))
    prev = "app"
    for i in range(5):
        g = f"grp{i}"
        b.node(Node(g, "group", connector="app", rule="OPEN", parents=(Parent(prev),), belongs=(prev,), inherits=(prev,) if i else ()))
        prev = g
    top = prev
    prev = top
    for i in range(1, 41):
        b.node(Node(f"v{i}", "record", connector="app", rule="OPEN", parents=(Parent(prev),), inherits=(prev,), belongs=(top,)))
        prev = f"v{i}"
    b.node(Node("leaf", "record", connector="app", rule="OPEN", parents=(Parent("v40"),), inherits=("v40",), belongs=(top,)))
    b.node(Node("alien", "record", connector="app", rule="OPEN", parents=(Parent("v10"),), inherits=("v10",), belongs=(top,), org="other"))
    b.grant("g:all", "grp0")
    b.grant("ann", "v17")
    b.member("bob", "g:all")
    for u in ("ann", "bob", "cat"):
        b.gate(u, "app")
    w = b.build()
    w = w.with_node(replace(w.node("v23"), inherits=()))
    return w.with_node(replace(w.node("v31"), parents=(*w.node("v31").parents, Parent("v3"))))


def edge_cases():  # noqa: ANN201
    """A KB that opens by its type alone (no APP_LEVEL model), a record hung under another organisation's folder, and an app
    limited to its creator that stores APP_LEVEL."""
    b = WorldBuilder()
    b.principal("ann")
    b.node(Node("kb2", "app", app_type="KB"))
    b.node(Node("ka", "record", connector="kb2", parents=(Parent("kb2"),), inherits=("kb2",), belongs=("kb2",)))
    b.node(Node("kb", "record", connector="kb2", parents=(Parent("ka"),), inherits=("ka",), belongs=("kb2",)))
    b.node(Node("d", "app", app_type="GOOGLE_DRIVE"))
    b.node(Node("sd", "group", connector="d", rule="OPEN", parents=(Parent("d"),), belongs=("d",)))
    b.node(Node("foreign", "record", connector="d", rule="OPEN", parents=(Parent("sd"),), inherits=("sd",), belongs=("sd",), org="other"))
    b.node(Node("orphan", "record", connector="d", rule="OPEN", parents=(Parent("foreign"),), inherits=("foreign",), belongs=("sd",)))
    b.node(Node("child", "record", connector="d", rule="OPEN", parents=(Parent("orphan"),), inherits=("orphan",), belongs=("sd",)))
    b.grant("ann", "sd")
    b.node(Node("lim", "app", app_type="JIRA", model="APP_LEVEL", access_limit="CREATOR", created_by="ann"))
    b.node(Node("lr", "record", connector="lim", rule="OPEN", parents=(Parent("lim"),), belongs=("lim",)))
    b.gate("ann", "kb2")
    b.gate("ann", "d")
    b.gate("ann", "lim")
    return b.build()


def worlds() -> list:
    out = [edge_cases(), very_deep(), deep_drive(), deep_kb()]
    for base, changes in ((deep_drive(), DRIVE_CHANGES), (deep_kb(), KB_CHANGES)):
        for c in changes:
            try:
                out.append(mutations.apply_all(base, c))
            except Exception:
                continue
    return list(dict.fromkeys(out))


async def test_closure_step_projection_equals_nodes_walk_and_memory_on_deep_trees(graph_layers) -> None:
    for layer in graph_layers:
        await _equal_on(layer)


async def _equal_on(layer) -> None:
    ws = worlds()
    await layer.preload(ws)
    view = layer._provider.permission_stamp_graph()
    compared = 0
    for world in ws:
        ns = await layer._ns(world)
        local = stamp_graph(world, "", org=ns.org)
        with world_org(ns):
            for app in (n for n in world.nodes if n.kind == "app" and n.org is None):
                records = [n.id for n in world.nodes if n.kind == "record" and n.connector == app.id and n.org is None]
                want = await ScopeProjector(local).project(ns.org, app.id, records)
                step = await ScopeProjector(view).project(ns.org, ns.id(app.id), [ns.id(r) for r in records])
                walk = await ScopeProjector(NodesOnly(view)).project(ns.org, ns.id(app.id), [ns.id(r) for r in records])
                for rid in records:
                    s, w, m = step[ns.id(rid)], walk[ns.id(rid)], want[rid]
                    assert (s.fields, s.refused, s.skipped) == (w.fields, w.refused, w.skipped), (rid, s, w)
                    assert (s.fields.stamp, s.refused, s.skipped) == (m.fields.stamp, m.refused, m.skipped), (rid, s, m)
                    assert tuple(sorted(ns.local(i) for i in s.fields.path_ids)) == m.fields.path_ids, rid
                    compared += 1
    assert compared > 150, (layer.name, compared)


async def test_one_closure_step_returns_the_whole_ancestry_of_this_org_only(graph_layers) -> None:
    for layer in graph_layers:
        await _whole_on(layer)


async def _whole_on(layer) -> None:
    world = very_deep()
    await layer.preload([world])
    view = layer._provider.permission_stamp_graph()
    ns = await layer._ns(world)
    with world_org(ns):
        found, apps = await view.closure_step(ns.org, frozenset({ns.id("v20")}))
        got = {ns.local(i) for i in found}
        want = {f"v{i}" for i in range(1, 21)} | {f"grp{i}" for i in range(5)} | {"app"}
        assert want <= got, (layer.name, sorted(want - got))      # 20 folders, the 5 chained groups and the app, in one read
        assert ns.id("app") in apps
        calls = []
        orig = view.closure_step

        async def counting(org, ids):  # noqa: ANN202
            calls.append(len(ids))
            return await orig(org, ids)

        view.closure_step = counting
        try:
            p = await ScopeProjector(view).project(ns.org, ns.id("app"), [ns.id("leaf")])
        finally:
            del view.closure_step
        assert not p[ns.id("leaf")].skipped
        assert len(calls) == 1, (layer.name, calls)      # 41 records below 5 chained groups: one round trip
        found, _ = await view.closure_step(ns.org, frozenset({ns.id("alien"), ns.id("v11")}))
        assert ns.id("alien") not in found, layer.name      # another org's node is never returned
    ec = edge_cases()
    await layer.preload([ec])
    ns2 = await layer._ns(ec)
    with world_org(ns2):
        found, apps = await view.closure_step(ns2.org, frozenset({ns2.id("child")}))
        assert ns2.id("foreign") not in found, (layer.name, "another organisation's ancestor was returned")
        assert {ns2.id("child"), ns2.id("orphan")} <= set(found), layer.name
        found, apps = await view.closure_step(ns2.org, frozenset({ns2.id("kb")}))
        assert apps[ns2.id("kb2")].opens, (layer.name, "a KB opens by its type")
        found, apps = await view.closure_step(ns2.org, frozenset({ns2.id("lr")}))
        assert not apps[ns2.id("lim")].opens, (layer.name, "an app limited to its creator opened by its stored model")
    oracle = OracleLayer()
    ids = [n.id for n in world.nodes]
    for viewer in world.users():
        truth = {i for i, e in oracle.explain(world, viewer, ids).items() if e.admitted}
        real = await layer.admitted(world, viewer, ids)
        assert {i for i in truth if world.node(i).kind == "record"} == {i for i in real if world.node(i).kind == "record"}, (layer.name, viewer)
