"""The unreadable-records property for the folder trail: a record's trail is the trail it has in the world where no node the reader
cannot read ever existed, each such node's children hanging from its parents. A hidden parent neither shortens it nor changes it
(review S3 R1-1), and a hidden folder between two readable ones is as if it were not there (the record-fields hidden-existence twins).

The provider is an in-memory graph at its interface (``get_record_parent_adjacency``, ``check_access``), building the
adjacency as the store providers do: the seeds, their record parents, the groups and apps their BELONGS_TO chains
reach, and each seed's own app (its ``connectorId``). The walk, the access step and the rendering are the real ones,
and both worlds are asked the same way. A trail always starts at the record's own app. The real-store versions are in
``tests/integration/graph_db/provenance_property_support``.
"""
from __future__ import annotations

import random
from dataclasses import dataclass, field
from types import SimpleNamespace

import pytest

from app.agents.actions.knowledge_graph.location import (
    resolve_ancestor_trails,
    shown_location,
)

ORG, USER = "org-1", "u-reader"


@dataclass
class Graph:
    """``kinds``: node id -> app | recordGroup | record; ``names``; ``parents``: child -> [(via, parent id)] in edge
    order; ``readable``: what the reader may read (apps are never checked)."""

    kinds: dict[str, str] = field(default_factory=dict)
    names: dict[str, str] = field(default_factory=dict)
    parents: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    group_types: dict[str, str] = field(default_factory=dict)
    #: A record's own app (``connectorId``); "A" unless set.
    apps: dict[str, str] = field(default_factory=dict)

    def node(self, nid: str, kind: str, name: str, *parents: tuple[str, str], group_type: str | None = None) -> None:
        self.kinds[nid], self.names[nid], self.parents[nid] = kind, name, list(parents)
        if group_type:
            self.group_types[nid] = group_type

    def without_unreadable(self, keep: set[str]) -> Graph:
        """The same graph with every non-app node the reader cannot read deleted, and its edges with it (``keep`` stays:
        the seeds). Kept for the cases where that world and the spliced one agree."""
        alive = {n for n, k in self.kinds.items() if k == "app" or n in self.readable or n in keep}
        return Graph(
            kinds={n: k for n, k in self.kinds.items() if n in alive},
            names={n: v for n, v in self.names.items() if n in alive},
            parents={n: [(via, p) for via, p in ps if p in alive] for n, ps in self.parents.items() if n in alive},
            readable=set(alive), group_types={n: t for n, t in self.group_types.items() if n in alive},
            apps=dict(self.apps),
        )

    def spliced(self, keep: set[str]) -> Graph:
        """The same graph as if every non-app node the reader cannot read had never existed (``keep`` stays: the
        seeds): each such node's children hang from its parents instead, by the edge a node of that kind is reached by."""
        alive = {n for n, k in self.kinds.items() if k == "app" or n in self.readable or n in keep}
        via_of = {"record": "nodeRelations", "recordGroup": "belongsTo", "app": "belongsTo"}

        def parents_of(n: str, seen: frozenset[str]) -> list[tuple[str, str]]:
            out: list[tuple[str, str]] = []
            for via, p in self.parents.get(n, ()):
                if p in seen or p not in self.kinds:
                    continue
                if p in alive:
                    out.append((via, p))
                else:
                    out.extend((via_of[self.kinds[q]], q) for _, q in parents_of(p, seen | {p}))
            return list(dict.fromkeys(out))

        return Graph(
            kinds={n: k for n, k in self.kinds.items() if n in alive},
            names={n: v for n, v in self.names.items() if n in alive},
            parents={n: parents_of(n, frozenset({n})) for n in alive},
            readable=set(alive), group_types={n: t for n, t in self.group_types.items() if n in alive},
            apps=dict(self.apps),
        )

    def app_of(self, rid: str) -> str:
        return self.apps.get(rid, "A")

    async def get_record_parent_adjacency(self, ids: list[str], org_id: str, *, max_depth: int = 20) -> dict:
        seen, todo = set(), [i for i in ids if i in self.kinds]
        while todo:
            n = todo.pop()
            if n in seen:
                continue
            seen.add(n)
            todo.extend(p for _, p in self.parents.get(n, ()))
        seen |= {self.app_of(i) for i in ids if i in self.kinds and self.app_of(i) in self.kinds}
        nodes = {n: {"id": n, "type": self.kinds[n], "name": self.names[n],
                     **({"groupType": self.group_types[n]} if n in self.group_types else {}),
                     **({"connectorId": self.app_of(n)} if self.kinds[n] == "record" else {})} for n in seen}
        parents = {n: [{"parent_id": p, "parent_type": self.kinds[p], "via": via} for via, p in self.parents.get(n, ())
                       if p in self.kinds] for n in seen}
        return {"nodes": nodes, "parents": parents}

    async def check_access(self, user_key: str, org_id: str, *, node_ids: list[str]) -> SimpleNamespace:
        return SimpleNamespace(node_ids=[n for n in node_ids if n in self.readable])


async def _shown(g: Graph, rid: str) -> list[str] | None:
    trails = await resolve_ancestor_trails([rid], graph_provider=g, org_id=ORG, user_key=USER,
                                           record_docs={rid: {"_key": rid, "connectorId": g.app_of(rid)}})
    return shown_location(trails.get(rid))


async def _same_as_deleted_world(g: Graph, rid: str) -> tuple[list[str] | None, list[str] | None]:
    return await _shown(g, rid), await _shown(g.spliced({rid}), rid)


async def test_an_unreadable_record_parent_does_not_hide_a_readable_group() -> None:
    """Counter-example A: S hangs under folder P (unreadable, in group H, unreadable) and belongs to group G
    (readable). The trail is the one through G."""
    g = Graph()
    g.node("A", "app", "Drive")
    g.node("G", "recordGroup", "Team", ("belongsTo", "A"))
    g.node("H", "recordGroup", "Private", ("belongsTo", "A"))
    g.node("P", "record", "Secret folder", ("belongsTo", "H"))
    g.node("S", "record", "s.pdf", ("nodeRelations", "P"), ("belongsTo", "G"))
    g.readable = {"S", "G"}
    shown, deleted = await _same_as_deleted_world(g, "S")
    assert shown == deleted == ["Drive", "Team"]


async def test_a_shared_folder_under_an_unshared_one_is_its_own_top() -> None:
    """Counter-example B: App -> P (not shared) -> Q (shared with the reader) -> S."""
    g = Graph()
    g.node("A", "app", "Drive")
    g.node("P", "record", "My stuff", ("belongsTo", "A"))
    g.node("Q", "record", "Shared folder", ("nodeRelations", "P"), ("belongsTo", "A"))
    g.node("S", "record", "s.pdf", ("nodeRelations", "Q"), ("belongsTo", "A"))
    g.readable = {"Q", "S"}
    shown, deleted = await _same_as_deleted_world(g, "S")
    assert shown == deleted
    assert "My stuff" not in (shown or [])
    assert shown == ["Drive", "Shared folder"]


async def test_a_folder_under_a_hidden_one_keeps_the_readable_folders_above_it() -> None:
    """App -> R (readable) -> H (hidden) -> Q (readable) -> S. The trail is R, then Q: H is as if it were not there,
    the same trail as in the world with no H at all."""
    g = Graph()
    g.node("A", "app", "Drive")
    g.node("R", "record", "Team", ("belongsTo", "A"))
    g.node("H", "record", "Private", ("nodeRelations", "R"))
    g.node("Q", "record", "Shared folder", ("nodeRelations", "H"))
    g.node("S", "record", "s.pdf", ("nodeRelations", "Q"))
    g.readable = {"R", "Q", "S"}
    without = Graph()
    without.node("A", "app", "Drive")
    without.node("R", "record", "Team", ("belongsTo", "A"))
    without.node("Q", "record", "Shared folder", ("nodeRelations", "R"))
    without.node("S", "record", "s.pdf", ("nodeRelations", "Q"))
    without.readable = {"R", "Q", "S"}
    shown, spliced = await _same_as_deleted_world(g, "S")
    assert shown == spliced == await _shown(without, "S") == ["Drive", "Team", "Shared folder"]


async def test_a_trail_cut_off_from_its_app_still_starts_at_the_app() -> None:
    """Counter-example B as the review drew it: the shared folder's only way to the app is through the unshared one.
    The app is never hidden from a reader of the record, so the trail is the app, then the shared folder."""
    g = Graph()
    g.node("A", "app", "Drive")
    g.node("P", "record", "My stuff", ("belongsTo", "A"))
    g.node("Q", "record", "Shared folder", ("nodeRelations", "P"))
    g.node("S", "record", "s.pdf", ("nodeRelations", "Q"))
    g.readable = {"Q", "S"}
    shown, deleted = await _same_as_deleted_world(g, "S")
    assert shown == deleted == ["Drive", "Shared folder"]


def _world(seed: int) -> tuple[Graph, list[str]]:
    """An app; 1-3 record groups (some nested, some under the app); 2-8 folder or file records, each in a group or
    the app, with 0-2 record parents among the earlier ones; about 60 % of the groups and records readable."""
    rng = random.Random(seed)
    g = Graph()
    g.node("A", "app", "App")
    groups = []
    for i in range(rng.randint(1, 3)):
        parent = ("belongsTo", rng.choice(groups)) if groups and rng.random() < 0.4 else ("belongsTo", "A")
        g.node(f"G{i}", "recordGroup", f"Group {i}", parent, group_type=rng.choice(["DRIVE", "SPACE", None]))
        groups.append(f"G{i}")
    records: list[str] = []
    for i in range(rng.randint(2, 8)):
        edges = [("nodeRelations", p) for p in rng.sample(records, k=min(len(records), rng.randint(0, 2)))]
        edges.append(("belongsTo", rng.choice(groups)) if rng.random() < 0.85 else ("belongsTo", "A"))
        name = "root" if rng.random() < 0.15 else f"Folder {i}"
        g.node(f"R{i}", "record", name, *edges)
        records.append(f"R{i}")
    g.readable = {n for n in [*groups, *records] if rng.random() < 0.6}
    seeds = [r for r in records if r in g.readable]
    return g, seeds


@pytest.mark.parametrize("seed", range(4000, 4400))
async def test_generated_worlds_show_the_deleted_worlds_trail(seed: int) -> None:
    g, seeds = _world(seed)
    for rid in seeds:
        shown, deleted = await _same_as_deleted_world(g, rid)
        assert shown == deleted, f"seed {seed} record {rid}: {shown} != {deleted}; {g.parents} readable={sorted(g.readable)}"


async def test_no_unreadable_name_in_any_generated_trail() -> None:
    for seed in range(4000, 4400):
        g, seeds = _world(seed)
        hidden = {g.names[n] for n in g.kinds if g.kinds[n] != "app" and n not in g.readable} - {
            g.names[n] for n in g.readable}
        for rid in seeds:
            assert not hidden & set(await _shown(g, rid) or []), f"seed {seed} record {rid}"


async def test_two_parents_give_one_trail_whatever_order_the_store_returns() -> None:
    """A store returns a record's parent edges in no set order (seen on Neo4j): the trail must not depend on it,
    or the same world shows two trails."""
    shown = []
    for order in (("P1", "P2"), ("P2", "P1")):
        g = Graph()
        g.node("A", "app", "Drive")
        g.node("P1", "record", "Plans", ("belongsTo", "A"))
        g.node("P2", "record", "Archive", ("belongsTo", "A"))
        g.node("S", "record", "s.pdf", *(("nodeRelations", p) for p in order))
        g.readable = {"P1", "P2", "S"}
        shown.append(await _shown(g, "S"))
    assert shown[0] == shown[1] == ["Drive", "Plans"]


async def test_a_file_shared_out_of_someone_elses_drive_starts_at_the_app() -> None:
    """The file and its folder sit in the owner's drive (group H, which the reader is not in); the folder is shared
    with the reader. Its only way to the app is through H."""
    g = Graph()
    g.node("A", "app", "Drive")
    g.node("H", "recordGroup", "Owner drive", ("belongsTo", "A"), group_type="DRIVE")
    g.node("Q", "record", "Shared folder", ("belongsTo", "H"))
    g.node("S", "record", "s.pdf", ("nodeRelations", "Q"), ("belongsTo", "H"))
    g.readable = {"Q", "S"}
    shown, deleted = await _same_as_deleted_world(g, "S")
    assert shown == deleted == ["Drive", "Shared folder"]


async def test_the_app_never_comes_from_the_path() -> None:
    """The record's own app decides the first segment. When the adjacency does not hold it, the trail has no app,
    even though a hidden folder reaches some app: the path never supplies it."""
    g = Graph()
    g.node("A", "app", "Drive")
    g.node("P", "record", "My stuff", ("belongsTo", "A"))
    g.node("S", "record", "s.pdf", ("nodeRelations", "P"))
    g.apps["S"] = "app-gone"
    g.readable = {"S"}
    assert await _shown(g, "S") is None


def _probe_world(seed: int) -> tuple[Graph, list[str]]:
    """The re-review's generator: groups nested or under the app; folder records with 0-2 earlier folders as
    parents, and Drive-style child folders with no BELONGS_TO edge of their own; about 60 % readable."""
    rng = random.Random(seed)
    g = Graph()
    g.node("A", "app", "Drive")
    groups: list[str] = []
    for i in range(rng.randint(1, 3)):
        parent = ("belongsTo", rng.choice(groups)) if groups and rng.random() < 0.4 else ("belongsTo", "A")
        g.node(f"G{i}", "recordGroup", f"Group {i}", parent)
        groups.append(f"G{i}")
    records: list[str] = []
    for i in range(rng.randint(2, 8)):
        edges = [("nodeRelations", p) for p in rng.sample(records, k=min(len(records), rng.randint(0, 2)))]
        roll = rng.random()
        if roll < 0.6 or not edges:
            edges.append(("belongsTo", rng.choice(groups)))
        elif roll < 0.7:
            edges.append(("belongsTo", "A"))
        g.node(f"R{i}", "record", f"Folder {i}", *edges)
        records.append(f"R{i}")
    g.readable = {n for n in [*groups, *records] if rng.random() < 0.6}
    return g, [r for r in records if r in g.readable]


@pytest.mark.parametrize("seed", range(78000, 78400))
async def test_probe_worlds_show_the_deleted_worlds_trail(seed: int) -> None:
    g, seeds = _probe_world(seed)
    for rid in seeds:
        shown, deleted = await _same_as_deleted_world(g, rid)
        assert shown == deleted, f"seed {seed} record {rid}: {shown} != {deleted}; {g.parents} readable={sorted(g.readable)}"
        assert shown and shown[0] == "Drive", f"seed {seed} record {rid}: {shown}"
