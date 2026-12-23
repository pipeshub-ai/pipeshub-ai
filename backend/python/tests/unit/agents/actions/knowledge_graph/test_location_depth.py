"""A folder trail in a deep hierarchy: what the reader is shown depends only on the folders they may read.

The stores read a record's parents a bounded number of hierarchy hops up, hidden folders included. The in-memory
provider here reads the same way: the seeds, their record parents up to ``max_depth`` hops, the groups and apps over
every record it reached, every parent edge of each node it returns, and each seed's own app. Two worlds that differ
only in folders the reader cannot read must give the same trail, at any depth; a chain longer than the read's
bound gives the same answer whatever it holds.
"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.agents.actions.knowledge_graph import location
from app.agents.actions.knowledge_graph.location import (
    resolve_ancestor_trails,
)

ORG, USER, FILE = "org-1", "u-reader", "file"


class Store:
    """``chain``: the folders from the drive down to the file, each ``(id, readable)``."""

    def __init__(self, chain: list[tuple[str, bool]]) -> None:
        self.kinds = {"A": "app", "G": "recordGroup", FILE: "record"}
        self.parents: dict[str, list[tuple[str, str]]] = {"G": [("belongsTo", "A")]}
        self.readable = {"G", FILE}
        above = None
        for fid, readable in chain:
            self.kinds[fid] = "record"
            self.parents[fid] = [*([("nodeRelations", above)] if above else []), ("belongsTo", "G")]
            if readable:
                self.readable.add(fid)
            above = fid
        self.parents[FILE] = [*([("nodeRelations", above)] if above else []), ("belongsTo", "G")]
        self.reads: list[int] = []

    async def get_record_parent_adjacency(self, ids: list[str], org_id: str, *, max_depth: int = 20) -> dict:
        self.reads.append(len(ids))
        depth = max(1, min(int(max_depth), 20))
        reached, level = {i for i in ids if i in self.kinds}, [i for i in ids if i in self.kinds]
        for _ in range(depth):
            level = [p for n in level for via, p in self.parents.get(n, ()) if via == "nodeRelations" and p not in reached]
            reached |= set(level)
        groups = {p for n in reached for via, p in self.parents.get(n, ()) if via == "belongsTo"}
        groups |= {p for g in list(groups) for _, p in self.parents.get(g, ())}
        keys = reached | groups | {"A"}
        nodes = {n: {"id": n, "type": self.kinds[n], "name": f"name-{n}", **({"connectorId": "A"} if self.kinds[n] == "record" else {})}
                 for n in keys}
        parents = {n: [{"parent_id": p, "parent_type": self.kinds[p], "via": via} for via, p in self.parents.get(n, ())] for n in keys}
        return {"nodes": nodes, "parents": parents}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: list[str]) -> SimpleNamespace:
        return SimpleNamespace(node_ids=[n for n in node_ids if n in self.readable])


def _hidden(readable: int, positions: list[int]) -> list[tuple[str, bool]]:
    """``readable`` readable folders, top first, with a hidden folder before readable folder ``i`` for each ``i`` in
    ``positions`` (``readable`` is right above the file). Readable folders keep their ids, so twins name the same."""
    out: list[tuple[str, bool]] = []
    for i in range(readable + 1):
        out += [(f"h{i}-{k}", False) for k in range(positions.count(i))]
        if i < readable:
            out.append((f"r{i}", True))
    return out


async def _told(store: Store, *ids: str) -> tuple[dict, set[str]]:
    failed: set[str] = set()
    trails = await resolve_ancestor_trails(list(ids or (FILE,)), graph_provider=store, org_id=ORG, user_key=USER,
                                           record_docs={i: {"_key": i, "connectorId": "A"} for i in ids or (FILE,)},
                                           failed_out=failed)
    return {rid: [s["id"] for s in t] for rid, t in trails.items()}, failed


# (readable folders, where hidden folders sit): total depths around the store's read bound of 20 hops.
TWINS = [
    (18, [9]),                # 19 folders
    (19, [0]),                # 20
    (18, [0, 9, 18]),         # 21: hidden at the top, in the middle, right above the file
    (20, [20]),               # 21: a hidden folder right above the file pushes the top one out of the first read
    (10, [0] * 5 + [5] * 5 + [10] * 5),   # 25
    (5, [0] * 10 + [2] * 15 + [5] * 10),  # 40
    (25, [0, 12, 25] * 5),    # 40, more readable folders than a trail shows
]


@pytest.mark.parametrize(("readable", "positions"), TWINS)
async def test_hidden_folders_change_nothing_at_any_depth(readable: int, positions: list[int]) -> None:
    without, _ = await _told(Store(_hidden(readable, [])))
    with_hidden, failed = await _told(Store(_hidden(readable, positions)))
    assert not failed
    assert with_hidden == without, f"{readable} readable + {len(positions)} hidden: {with_hidden} != {without}"
    assert not any(seg.startswith("h") for seg in with_hidden[FILE])


async def test_a_deep_readable_chain_shows_the_nearest_readable_folders_and_starts_at_the_app() -> None:
    trail, failed = await _told(Store(_hidden(25, [])))
    assert not failed
    # the walk names at most 20 readable steps; the app goes in front of a walk that stops short of it
    assert trail[FILE] == ["A", *(f"r{i}" for i in range(5, 25))], trail


async def test_a_chain_past_the_read_bound_gets_no_trail_whatever_it_holds() -> None:
    bound = location._MAX_HOPS
    readable_only, failed_a = await _told(Store(_hidden(bound + 1, [])))
    mostly_hidden, failed_b = await _told(Store(_hidden(3, [0] * (bound - 3) + [3, 3])))
    assert failed_a == failed_b == {FILE}
    assert readable_only == mostly_hidden == {FILE: ["A"]}, (readable_only, mostly_hidden)


async def test_a_chain_at_the_read_bound_is_read_whole() -> None:
    bound = location._MAX_HOPS
    without, _ = await _told(Store(_hidden(3, [])))
    at_bound, failed = await _told(Store(_hidden(3, [0] * (bound - 3))))
    assert not failed and at_bound == without


async def test_a_long_run_of_hidden_folders_is_spliced_without_recursion() -> None:
    without, _ = await _told(Store(_hidden(2, [])))
    long_run, failed = await _told(Store(_hidden(2, [1] * 990)))
    assert not failed and long_run == without


async def test_reads_are_bounded_and_one_read_answers_a_shallow_chain() -> None:
    shallow = Store(_hidden(5, [2]))
    await _told(shallow)
    assert len(shallow.reads) == 1
    deep = Store(_hidden(3, [0] * 2000))
    await _told(deep)
    assert len(deep.reads) <= 1 + -(-location._MAX_HOPS // 20), deep.reads


async def test_each_record_of_a_batch_is_told_what_it_is_told_alone() -> None:
    store = Store(_hidden(4, [0] * (location._MAX_HOPS + 5)))
    # a second record right under the top folder, which is hidden: its own chain is short
    store.kinds["near"], store.parents["near"] = "record", [("nodeRelations", "h0-0"), ("belongsTo", "G")]
    store.readable.add("near")
    alone_file, _ = await _told(store, FILE)
    alone_near, _ = await _told(store, "near")
    both, failed = await _told(store, FILE, "near")
    assert both == {**alone_file, **alone_near} and failed == {FILE}


async def test_a_cycle_ends_the_read() -> None:
    store = Store(_hidden(3, [1]))
    store.parents["r0"].insert(0, ("nodeRelations", "r2"))
    trail, _ = await _told(store)
    assert trail[FILE][0] == "A" and len(trail[FILE]) == len(set(trail[FILE]))


class _Counting(dict):
    """A parents map that counts its reads, so the walk's cost is measured in reads, not in seconds."""

    reads = 0

    def get(self, key, default=None):  # noqa: ANN001, ANN201
        type(self).reads += 1
        return super().get(key, default)


async def test_many_paths_through_hidden_folders_cost_reads_linear_in_the_folders() -> None:
    """Forty levels of two hidden folders each, every one the parent of both below it: 2**40 paths, 80 folders."""
    store = Store([("top", True)])
    below = ["top"]
    for level in range(40):
        pair = [f"x{level}a", f"x{level}b"]
        for fid in pair:
            store.kinds[fid] = "record"
            store.parents[fid] = [*(("nodeRelations", p) for p in below), ("belongsTo", "G")]
        below = pair
    store.parents[FILE] = [*(("nodeRelations", p) for p in below), ("belongsTo", "G")]
    adjacency, unread = await location.read_parent_adjacency(store, [FILE], ORG)
    assert not unread
    adjacency["parents"] = _Counting(adjacency["parents"])
    _Counting.reads = 0
    trail = location.walk_ancestors(FILE, adjacency, readable=store.readable | {FILE}, own_app="A")
    assert [seg["id"] for seg in trail] == ["A", "G", "top"]
    assert _Counting.reads < 10 * len(adjacency["nodes"]), _Counting.reads


class _GroupCut:
    """The file sits in a group whose parent group the store's read did not reach (its group walk is bounded too): the
    group edge names a parent the adjacency does not hold."""

    async def get_record_parent_adjacency(self, ids: list[str], org_id: str, *, max_depth: int = 20) -> dict:
        nodes = {"A": {"id": "A", "type": "app", "name": "A"},
                 "g-near": {"id": "g-near", "type": "recordGroup", "name": "near"},
                 FILE: {"id": FILE, "type": "record", "name": FILE, "connectorId": "A"}}
        parents = {FILE: [{"parent_id": "g-near", "parent_type": "recordGroup", "via": "belongsTo"}],
                   "g-near": [{"parent_id": "g-far", "parent_type": "recordGroup", "via": "belongsTo"}]}
        return {"nodes": nodes, "parents": parents}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: list[str]) -> SimpleNamespace:
        return SimpleNamespace(node_ids=list(node_ids))


async def test_a_group_chain_the_read_did_not_hold_whole_gets_no_trail() -> None:
    adjacency, unread = await location.read_parent_adjacency(_GroupCut(), [FILE], ORG)
    assert unread == {FILE}, "a group parent outside the read: the trail is not known to be whole"
    trail, failed = await _told(_GroupCut())  # type: ignore[arg-type]
    assert failed == {FILE} and trail == {FILE: ["A"]}
