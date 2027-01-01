# ruff: noqa: ANN401
"""How many stamp-graph reads a page of scope work costs: never one per record.

The rewrite plans a page of virtual records with one projection (the app and the ancestry of the whole page in one read), and the
per-record membership sync reads a record's ancestry and its app's facts in one round trip, in the same gather as the membership read.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest

from app.core.org_context import for_org
from app.services.permissions.fakes import InMemoryStampGraph
from app.services.permissions.ports import StampApp, StampNode
from app.services.permissions.projector import ScopeProjector
from app.services.permissions.scope_fields import ScopeFields
from app.services.vector_db import membership

from .rewrite_kit import Env
from .scenario import WorldStore
from .stamp_world import ORG
from .store_harness import read_stamps

W = WorldStore()


@pytest.fixture(autouse=True)
def _writers_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("app.services.permissions.mode.SCOPE_FIELDS_ON", True)


def _reads(stamps: InMemoryStampGraph) -> int:
    return len(stamps.reads) + stamps.app_reads


async def test_a_rewrite_page_costs_the_same_stamp_reads_whatever_its_size() -> None:
    env = await Env.make(W.world("golden/confluence_hr"))
    stamps = env.graph.permission_stamp_graph()
    vrids = sorted(set(env.vrids().values()))
    assert len(vrids) >= 5

    before = _reads(stamps)
    one, _ = await env.job._plans(ORG, vrids[:1])
    for_one = _reads(stamps) - before

    before = _reads(stamps)
    page, unplaced = await env.job._plans(ORG, vrids)
    for_page = _reads(stamps) - before

    assert not unplaced
    assert for_page <= for_one + 2, f"{for_page} stamp reads for {len(vrids)} virtual records, {for_one} for one"
    # the batch decides what one at a time decides
    for v in vrids:
        alone, _ = await env.job._plans(ORG, [v])
        assert alone[v] == page[v], v


async def _all_deleted(monkeypatch: pytest.MonkeyPatch, failure: Exception | None = None) -> tuple[Env, list[str], list[dict[str, bool]]]:
    """A stamped world whose records are all deleted since, its virtual records, and the collection listings made from now on."""
    env = await Env.make(W.world("golden/confluence_hr"))
    vrids = sorted(set(env.vrids().values()))
    assert len(vrids) >= 5
    stamps = env.graph.permission_stamp_graph()
    stamps.node_map = {i: replace(n, deleted=True) if n.kind == "record" else n for i, n in stamps.node_map.items()}
    listings: list[dict[str, bool]] = []
    real = env.loaded.locator.all_collections

    async def counted(**kwargs: bool) -> Any:
        listings.append(kwargs)
        if failure is not None:
            raise failure
        return await real(**kwargs)

    monkeypatch.setattr(env.loaded.locator, "all_collections", counted)
    return env, vrids, listings


async def test_a_page_of_deleted_records_lists_the_collections_once_to_write_and_once_to_prove(monkeypatch: pytest.MonkeyPatch) -> None:
    env, vrids, listings = await _all_deleted(monkeypatch)
    with for_org(ORG, job="test"):
        await env.job.write_gone(ORG, env.apps[0], vrids)
    assert listings == [{"fresh": True, "strict": True}] * 2, f"{len(listings)} listings for {len(vrids)} virtual records"
    stored = await read_stamps(env.vdb, env.loaded)
    assert {stored[v] for v in env.loaded.points} == {ScopeFields.legacy()}


async def test_a_failed_collection_listing_leaves_every_deleted_record_of_the_page_unplaced(monkeypatch: pytest.MonkeyPatch) -> None:
    env, vrids, listings = await _all_deleted(monkeypatch, ConnectionError("down"))
    plans, unplaced = await env.job._plans(ORG, vrids)
    assert not plans and unplaced == dict.fromkeys(vrids, "ConnectionError: down")
    assert len(listings) == 1


def _chain(org: str) -> InMemoryStampGraph:
    """app <- space (a record group) <- page <- comment: the comment's whole closure is three levels above it."""
    nodes = {
        "app": StampNode("app", "app", "app"),
        "space": StampNode("space", "group", "app", parents=("app",)),
        "page": StampNode("page", "record", "app", parents=("space",), groups=("space",), vrid="v-page"),
        "comment": StampNode("comment", "record", "app", parents=("page",), groups=("space",), vrid="v-comment"),
    }
    return InMemoryStampGraph(org, {"app": StampApp("CONFLUENCE", False, False)}, nodes)


async def test_a_record_and_its_app_are_read_in_one_round_trip_per_three_levels() -> None:
    graph = _chain(ORG)
    (fields, outcomes) = await ScopeProjector(graph).project_virtual_record(ORG, {"page": "app"})
    assert graph.app_reads == 0      # the app's facts come with the record's row
    assert len(graph.reads) == 1      # page, space and app in one read
    assert not outcomes[0].skipped

    graph = _chain(ORG)
    await ScopeProjector(graph).project_virtual_records(ORG, {"v-page": {"page": "app"}, "v-comment": {"comment": "app"}})
    assert graph.app_reads == 0
    assert len(graph.reads) == 1      # both records and all their ancestors in one read, not one read per record


async def test_a_prefetched_closure_serves_one_projection_and_is_then_read_again() -> None:
    graph = _chain(ORG)
    projector = ScopeProjector(graph)
    await projector.prefetch(ORG, ["page"])
    reads = len(graph.reads)
    first = await projector.project_virtual_record(ORG, {"page": "app"})
    assert len(graph.reads) == reads      # served from the prefetch
    await projector.project_virtual_record(ORG, {"page": "app"})
    assert len(graph.reads) == reads + 1      # a second projection reads the graph again
    assert first[0] == (await ScopeProjector(_chain(ORG)).project_virtual_record(ORG, {"page": "app"}))[0]


async def test_a_failed_prefetch_leaves_the_read_to_the_projection() -> None:
    graph = _chain(ORG)
    projector = ScopeProjector(graph)
    graph.failure = ConnectionError("down")
    await projector.prefetch(ORG, ["page"])      # swallowed
    graph.failure = None
    fields, _ = await projector.project_virtual_record(ORG, {"page": "app"})
    assert fields == (await ScopeProjector(_chain(ORG)).project_virtual_record(ORG, {"page": "app"}))[0]


async def test_the_membership_read_runs_the_stamp_read_alongside_with_the_records_it_found() -> None:
    env = await Env.make(W.world("golden/confluence_hr"))
    vrid = sorted(set(env.vrids().values()))[0]
    seen: list[list[str]] = []

    async def alongside(keys: list[str]) -> None:
        seen.append(keys)

    state = await membership.resolve_virtual_record_state(env.graph, vrid, org_id=ORG, alongside=alongside)
    assert seen == [[membership._record_key(d) for d in state.records]]


async def test_the_sync_projects_from_the_prefetch(monkeypatch: pytest.MonkeyPatch) -> None:
    env = await Env.make(W.world("golden/confluence_hr"))
    vrid = sorted(set(env.vrids().values()))[0]
    prefetched: list[Any] = []
    real = ScopeProjector.prefetch

    async def spy(self: ScopeProjector, org_id: str, ids: Any) -> None:
        prefetched.append(list(ids))
        await real(self, org_id, ids)

    monkeypatch.setattr(ScopeProjector, "prefetch", spy)
    with for_org(ORG, job="test"):
        await membership.sync_vector_membership(env.vdb, env.loaded.locator, env.graph, vrid, None)
    assert prefetched, "the sync did not read the stamp graph alongside the membership"
    assert not await env.problems()


def _deep(depth: int) -> InMemoryStampGraph:
    """app <- space <- r1 <- r2 <- ... <- r{depth}: every record in the space, each a child of the one above."""
    nodes = {"app": StampNode("app", "app", "app"), "space": StampNode("space", "group", "app", parents=("app",))}
    parent = "space"
    for i in range(1, depth + 1):
        nodes[f"r{i}"] = StampNode(f"r{i}", "record", "app", parents=(parent,), inherits=frozenset({parent}), groups=("space",), vrid=f"v{i}")
        parent = f"r{i}"
    return InMemoryStampGraph(ORG, {"app": StampApp("CONFLUENCE", False, False)}, nodes)


@pytest.mark.parametrize("depth", [9, 40])
async def test_a_deep_record_costs_one_stamp_read_whatever_its_depth(depth: int) -> None:
    graph = _deep(depth)
    fields, outcomes = await ScopeProjector(graph).project_virtual_record(ORG, {f"r{depth}": "app"})
    assert not outcomes[0].skipped and not outcomes[0].refused
    assert (len(graph.reads), graph.app_reads) == (1, 0), graph.reads

    graph = _deep(depth)      # a page of records at every depth: still one read
    await ScopeProjector(graph).project_virtual_records(ORG, {f"v{i}": {f"r{i}": "app"} for i in range(1, depth + 1)})
    assert (len(graph.reads), graph.app_reads) == (1, 0), graph.reads


@pytest.mark.parametrize("depth", [9, 40])
async def test_a_deep_record_projects_as_the_per_level_walk_does(depth: int) -> None:
    class NodesOnly:
        def __init__(self, g: InMemoryStampGraph) -> None:
            self.app, self.nodes = g.app, g.nodes

    want = await ScopeProjector(NodesOnly(_deep(depth))).project_virtual_record(ORG, {f"r{depth}": "app"})  # type: ignore[arg-type]
    got = await ScopeProjector(_deep(depth)).project_virtual_record(ORG, {f"r{depth}": "app"})
    assert got == want


async def test_one_projector_never_serves_a_node_from_an_earlier_read() -> None:
    """Two records under one folder that is shared on its own (no inheritance, a grant), projected by one projector in two calls, as
    `project_virtual_records` does app by app. The folder is deleted between the calls and its edge to the second record left dangling
    (ArangoDB can leave one): the second record is decided on the graph as it is now, not on the folder as the first call read it."""
    nodes = {
        "A": StampNode("A", "app", "A"),
        "space": StampNode("space", "group", "A", parents=("A",)),
        "folder": StampNode("folder", "record", "A", parents=("space",), groups=("space",), granted=True),
        "a1": StampNode("a1", "record", "A", parents=("folder",), inherits=frozenset({"folder"}), groups=("space",), vrid="va"),
        "b1": StampNode("b1", "record", "A", parents=("folder",), inherits=frozenset({"folder"}), groups=("space",), vrid="vb"),
    }
    graph = InMemoryStampGraph(ORG, {"A": StampApp("CONFLUENCE", False, False)}, dict(nodes))
    projector = ScopeProjector(graph)
    await projector.project(ORG, "A", ["a1"])
    del graph.node_map["folder"]      # type: ignore[attr-defined]
    after = await projector.project(ORG, "A", ["b1"])
    fresh = await ScopeProjector(graph).project(ORG, "A", ["b1"])
    assert after == fresh
