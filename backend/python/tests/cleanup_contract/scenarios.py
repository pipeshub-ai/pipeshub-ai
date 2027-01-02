"""The cleanup contract: one async function per rule, the same expected result on every graph backend.

A scenario reads and writes only through ``IGraphDBProvider`` and asserts what the rule says, computed from the world
(never from a backend). ``SCENARIOS`` lists them with the parts of the world each builds and, per backend, a known
gap: the drivers (``tests/integration/graph_db/test_cleanup_contract_real_backends.py`` for Neo4j and ArangoDB,
``tests/integration/graph_db/postgres/test_cleanup_contract.py`` for PostgreSQL) run a known gap as a strict xfail,
so the fix that closes it turns the case green and the marker has to go (a gap that shows only on some runs, listed in
``flaky``, is a non-strict xfail).
"""

from __future__ import annotations

import contextlib
import importlib.util
from collections import defaultdict
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from unittest.mock import patch

from app.exceptions.graph_db_exceptions import GraphWriteError
from app.services.graph_db.arango.arango_http_provider import EDGE_COLLECTIONS
from app.services.graph_db.common import orphan_nodes as orphan_rule
from app.services.graph_db.common.full_sync_unlink import (
    PARENT_RELATIONSHIP_TYPES,
    TRACKED_COLLECTIONS,
)
from app.services.graph_db.common.orphan_nodes import ORPHAN_SWEEP_COLLECTIONS
from app.services.graph_db.conditions import (
    CONTAINS_TEXT,
    EQ,
    GE,
    IS_NULL,
    IS_TRUE,
    NOT_FALSE,
    NOT_NULL,
    NOT_TRUE,
    NULL_OR_EQ,
    NULL_OR_LE,
    ONE_OF,
    Cond,
    EdgeSpec,
    holds,
)
from tests.cleanup_contract import world as W

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable

    from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
    from tests.cleanup_contract.world import Ctx, World

#: Every edge collection of the schema: "no edge touches X" is asked of each.
EDGE_COLLS: tuple[str, ...] = tuple(name for name, _ in EDGE_COLLECTIONS)


# ---- interface reads the scenarios share -----------------------------------------------------------------------------

async def exists(g: IGraphDBProvider, coll: str, key: str) -> bool:
    return await g.get_document(key, coll, raise_on_error=True) is not None


def _other(edge: dict[str, Any], end: str) -> str:
    return str(edge.get(f"{end}_id") or edge.get(f"_{end}") or "")


async def touching(g: IGraphDBProvider, coll: str, key: str) -> list[str]:
    """``edge collection: other end`` for every edge from or to the node, over every edge collection."""
    found: list[str] = []
    node = f"{coll}/{key}"
    for ec in EDGE_COLLS:
        found.extend(f"{ec}:->{_other(e, 'to')}" for e in await g.get_edges_from_node(node, ec, raise_on_error=True))
        found.extend(f"{ec}:<-{_other(e, 'from')}" for e in await g.get_edges_to_node(node, ec, raise_on_error=True))
    return found


async def has_edge(g: IGraphDBProvider, coll: str, frm: tuple[str, str], to: tuple[str, str]) -> bool:
    edges = await g.get_edges_from_node(f"{frm[0]}/{frm[1]}", coll, raise_on_error=True)
    return any(_other(e, "to").rsplit("/", 1)[-1] == to[1] for e in edges)


def same(got: Any, expected: Any) -> None:  # noqa: ANN401
    """Equality that names both sides when it fails (this module is not rewritten by pytest)."""
    if got != expected:
        raise AssertionError(f"got {got!r}, expected {expected!r}")


def sample(items: list[Any], scale: W.Scale, keep: int = 300) -> list[Any]:
    """Every item at scale 1. At scale big every item that is not bulk (its text names no 'bulk' key), and an even
    spread of ``keep`` of the bulk ones: asking about each of 200k nodes takes hours."""
    if not scale.big:
        return items
    core = [i for i in items if "bulk" not in str(i)]
    bulk = [i for i in items if "bulk" in str(i)]
    if len(bulk) <= keep:
        return core + bulk
    step = len(bulk) / keep
    return core + [bulk[int(i * step)] for i in range(keep)]


def bulk_keys(w: World) -> set[str]:
    return {k for keys in w.bulk.values() for k in keys}


# ---- orphans ---------------------------------------------------------------------------------------------------------

@dataclass
class Sweep:
    deleted: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    examined: dict[str, int] = field(default_factory=lambda: defaultdict(int))
    legacy: int = 0
    pages: int = 0


async def sweep(g: IGraphDBProvider, org_id: str, page: int, *, dry_run: bool, legacy: bool,
                collections: tuple[str, ...] = ORPHAN_SWEEP_COLLECTIONS) -> Sweep:
    out = Sweep()
    for coll in collections:
        after: str | None = None
        for _ in range(1_000_000):
            res = await g.delete_orphan_nodes(org_id, coll, older_than_ms=W.CUTOFF, after_key=after, limit=page,
                                              dry_run=dry_run, include_legacy_stub_users=legacy)
            out.pages += 1
            out.examined[coll] += res["examined"]
            out.deleted[coll] |= set(res["deleted"])
            out.legacy += res["legacy_candidates"]
            nxt = res["next_key"]
            if nxt is None:
                break
            assert after is None or nxt > after, f"{coll}: next_key went back from {after} to {nxt}"
            after = nxt
    return out


def _swept(w: World, org: str, coll: str) -> int:
    """How many of ``org``'s nodes the sweep examines in ``coll``: its own (its external orgs among the orgs)."""
    docs = w.nodes[org].get(coll, {})
    if coll == W.ORGS:
        return sum(1 for d in docs.values() if d.get("isExternal") is True and d.get("parentOrgId") == w.orgs[org])
    return sum(1 for d in docs.values() if d.get("orgId") == w.orgs[org])


def _nonempty(d: dict[str, set[str]]) -> dict[str, set[str]]:
    return {k: v for k, v in d.items() if v}


async def orphans_sweep(ctx: Ctx, w: World) -> None:
    """Dry run deletes nothing; the live sweep deletes exactly the orphans, with their edges, pages every node of the
    org once and touches nothing else; legacy stubs are counted, and deleted only when asked."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    expected = W.orphans_expected(w, "A", legacy=False)
    with ctx.timed("dry_run"):
        dry = await sweep(g, a, ctx.scale.page, dry_run=True, legacy=False)
    assert _nonempty(dry.deleted) == _nonempty(expected), "dry run would delete other nodes"
    for coll, key in sample(w.all_nodes("A"), ctx.scale):
        assert await exists(g, coll, key), f"the dry run deleted {coll}/{key}"
    with ctx.timed("sweep"):
        live = await sweep(g, a, ctx.scale.page, dry_run=False, legacy=False)
    same(_nonempty(live.deleted), _nonempty(expected))
    assert live.legacy == 1, f"legacy stub users counted: {live.legacy}"
    for coll in ORPHAN_SWEEP_COLLECTIONS:
        assert live.examined[coll] == _swept(w, "A", coll), f"{coll}: examined {live.examined[coll]}, has {_swept(w, 'A', coll)}"
    gone = {(c, k) for c, keys in expected.items() for k in keys}
    for coll, key in sample(sorted(gone), ctx.scale):
        assert not await exists(g, coll, key), f"{coll}/{key} is still there"
        assert await touching(g, coll, key) == [], f"edges left on {coll}/{key}"
    for org in ("A", "B"):
        gx = ctx.graph(w.orgs[org])
        for coll, key in sample([n for n in w.all_nodes(org) if n not in gone], ctx.scale):
            assert await exists(gx, coll, key), f"{coll}/{key} of org {org} was deleted"
    with ctx.timed("legacy"):
        leg = await sweep(g, a, ctx.scale.page, dry_run=False, legacy=True, collections=(W.USERS,))
    assert _nonempty(leg.deleted) == {W.USERS: {w.k("A", "legacy")}}


async def orphans_link_meanwhile(ctx: Ctx, w: World) -> None:
    """A link written after the page was read and before the delete keeps the node."""
    a = w.orgs["A"]
    stub = w.k("A", "stub-old")
    module = orphan_rule
    original = module.pick_orphans
    wrote: list[bool] = []

    async def link(graph_for: Callable[[str], IGraphDBProvider]) -> None:
        assert await graph_for(a).batch_create_edges(
            [{"from_id": stub, "from_collection": W.USERS, "to_id": w.k("A", "o-rec"), "to_collection": W.RECORDS,
              "type": "USER", "role": "READER", "createdAtTimestamp": W.RECENT, "updatedAtTimestamp": W.RECENT}],
            W.PERMISSION)

    def pick_then_link(collection: str, rows: Any, *args: Any, **kwargs: Any) -> tuple[list[str], int]:  # noqa: ANN401
        picked = original(collection, rows, *args, **kwargs)
        if collection == W.USERS and stub in picked[0] and not wrote:
            ctx.aside(link)
            wrote.append(True)
        return picked

    with patch.object(module, "pick_orphans", pick_then_link):
        res = await ctx.graph(a).delete_orphan_nodes(a, W.USERS, older_than_ms=W.CUTOFF, after_key=None, limit=10_000,
                                                     dry_run=False)
    assert wrote, "the stub was not picked, so nothing was raced"
    assert stub not in res["deleted"]
    assert await exists(ctx.graph(a), W.USERS, stub), "a node linked meanwhile was deleted"


def _person_without_org(w: World) -> None:
    w.node("A", W.PEOPLE, w.k("A", "person-noorg"), email=f"{w.k('A', 'pn')}@x.example",
           createdAtTimestamp=W.OLD, updatedAtTimestamp=W.OLD)


async def orphans_skip_nodes_without_org(ctx: Ctx, w: World) -> None:
    """The sweep is of the org's nodes: one that names no org is not the org's to delete."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    await sweep(g, a, ctx.scale.page, dry_run=False, legacy=False, collections=(W.PEOPLE,))
    assert await exists(g, W.PEOPLE, w.k("A", "person-noorg")), "a node without orgId was swept"


# ---- org erase -------------------------------------------------------------------------------------------------------

async def org_erase(ctx: Ctx, w: World) -> None:
    """Page by page until 0: no node of A is left in any collection, no edge touches one, the count is 0, and B is as
    it was."""
    a, b = w.orgs["A"], w.orgs["B"]
    ga, gb = ctx.graph(a), ctx.graph(b)
    total = len(w.all_nodes("A"))
    pages, removed = 0, 0
    with ctx.timed("erase"):
        while True:
            n = await ga.delete_org_data_page(a, ctx.scale.budget)
            pages += 1
            removed += n
            if n == 0:
                break
            assert pages <= total + 10, f"no end after {pages} pages"
    ctx.timings["erase_pages"] = pages
    with ctx.timed("count"):
        left = await ga.count_org_nodes(a)
    residue = []
    for coll, key in sample(w.all_nodes("A"), ctx.scale, keep=2000):
        if await exists(ga, coll, key):
            residue.append(f"{coll}/{key}")
    edges = []
    for coll, key in sample(w.all_nodes("A"), ctx.scale):
        for g in (ga, gb):
            edges += [f"{coll}/{key} {t}" for t in await touching(g, coll, key)]
    missing = [f"{c}/{k}" for c, k in sample(w.all_nodes("B"), ctx.scale, keep=2000) if not await exists(gb, c, k)]
    b_edges = [e for e in w.edges if e.org == "B" and w.owner(*e.frm) == "B" and w.owner(*e.to) == "B"]
    lost = [f"{e.coll} {e.frm[1]}->{e.to[1]}" for e in sample(b_edges, ctx.scale)
            if not await has_edge(gb, e.coll, e.frm, e.to)]
    assert not residue, f"{len(residue)} node(s) of A left: {residue[:10]}"
    assert not edges, f"edges still touch A's nodes: {edges[:10]}"
    assert left == 0, f"count_org_nodes says {left}"
    assert not missing and not lost, f"B lost nodes {missing[:5]} and edges {lost[:5]}"


async def org_count_nodes_only(ctx: Ctx, w: World) -> None:
    """Before the erase, count_org_nodes counts every node the erase removes (the org node, nodes naming the org or
    only its connector, type nodes, its external orgs) and nothing else: no edge."""
    a = w.orgs["A"]
    same(await ctx.graph(a).count_org_nodes(a), len(w.all_nodes("A")))


# ---- full sync -------------------------------------------------------------------------------------------------------

def _app_records(w: World, org: str = "A") -> dict[str, dict[str, Any]]:
    app = w.k(org, "app")
    return {k: d for k, d in w.nodes[org].get(W.RECORDS, {}).items() if d.get("connectorId") == app}


def _children(w: World) -> dict[str, set[str]]:
    """Record key -> its PARENT_CHILD and ATTACHMENT record children."""
    out: dict[str, set[str]] = defaultdict(set)
    for e in w.edges:
        if (e.coll == W.NODE_RELATIONS and e.frm[0] == W.RECORDS and e.to[0] == W.RECORDS
                and dict(e.props).get("relationshipType") in PARENT_RELATIONSHIP_TYPES):
            out[e.frm[1]].add(e.to[1])
    return out


async def full_sync_plan(ctx: Ctx, w: World) -> None:
    """The plan's unlink and outside-window sets, and the live count, follow the window rule."""
    g = ctx.graph(w.orgs["A"])
    app, seen = w.k("A", "app"), W.full_sync_seen(w)
    records = _app_records(w)
    outside_records = {w.k("A", "fs-old"), w.k("A", "fs-thread-rec")}
    expected_unlink = {W.RECORDS: set(records) - seen - outside_records,
                       W.RECORD_GROUPS: {k for k, d in w.nodes["A"][W.RECORD_GROUPS].items()
                                         if d.get("connectorId") == app and k != w.k("A", "fs-thread")},
                       W.GROUPS: {w.k("A", "fs-ugroup")}}
    expected_outside = {W.RECORDS: outside_records, W.RECORD_GROUPS: {w.k("A", "fs-thread")}}
    with ctx.timed("plan"):
        plan = await g.plan_nodes_missed_by_full_sync(app, {W.RECORDS: sorted(seen)}, window_start_ms=W.OLD + 100,
                                                      windowed_group_types={"SLACK_THREAD"})
    got_unlink = {c: set(v) for c, v in plan.unlink.items() if v}
    got_outside = {c: set(v) for c, v in plan.outside_window.items() if v}
    same(got_unlink, _nonempty(expected_unlink))
    same(got_outside, expected_outside)
    assert set(plan.unlink) >= set(TRACKED_COLLECTIONS)
    same(plan.live_records, sum(1 for d in records.values() if d.get("isDeleted") is not True))


async def full_sync_keep(ctx: Ctx, w: World) -> None:
    """Kept among the unseen: trashed records, uploads, and the parent of a record the sync saw."""
    g = ctx.graph(w.orgs["A"])
    app, seen = w.k("A", "app"), W.full_sync_seen(w)
    records = _app_records(w)
    unseen = sorted(set(records) - seen)
    unseen_set, children = set(unseen), _children(w)
    expected = {k for k in unseen if records[k].get("isDeleted") is True or records[k].get("origin") == "UPLOAD"
                or any(c not in unseen_set for c in children.get(k, ()))}
    assert {w.k("A", "fs-trashed"), w.k("A", "fs-upload"), w.k("A", "fs-parent")} <= expected
    got: set[str] = set()
    with ctx.timed("keep"):
        for i in range(0, len(unseen), 5000):
            got |= await g.get_unseen_records_to_keep(app, unseen[i:i + 5000], unseen_set)
    same(got, expected)


async def full_sync_without_grants(ctx: Ctx, w: World) -> None:
    """Nobody can read a record with no grant on it and no inheritPermissions from it; inheriting counts as granted."""
    g = ctx.graph(w.orgs["A"])
    app = w.k("A", "app")
    ids = sorted(_app_records(w))
    granted = {e.to[1] for e in w.edges if e.coll == W.PERMISSION and e.to[0] == W.RECORDS}
    inherits = {e.frm[1] for e in w.edges if e.coll == W.INHERIT and e.frm[0] == W.RECORDS}
    expected = {k for k in ids if k not in granted and k not in inherits}
    assert w.k("A", "fs-nogrant") in expected and w.k("A", "fs-inherit") not in expected
    got: set[str] = set()
    with ctx.timed("without_grants"):
        for i in range(0, len(ids), 5000):
            got |= set(await g.get_records_without_grants(app, ids[i:i + 5000]))
    same(got, expected)


def _other_org_record(w: World) -> None:
    W.record(w, "B", "fs-foreign", connector=w.k("A", "app"))


async def full_sync_stays_in_org(ctx: Ctx, w: World) -> None:
    """A record of another org is not one of the connector's, whatever connectorId it carries."""
    got = await ctx.graph(w.orgs["A"]).get_records_without_grants(w.k("A", "app"), [w.k("B", "fs-foreign")])
    assert got == [], f"another org's record was listed: {got}"


async def connector_delete_edges(ctx: Ctx, w: World) -> None:
    """A connector delete leaves no edge on a node it removed: ArangoDB runs its edge pass outside the unit that
    deletes the nodes, so there a collection that fails once is tried again, and a grant a straggling sync writes after
    the pass goes too, or finds its record gone and is refused."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    app = w.k("A", "app")
    records = sorted(_app_records(w))
    late = records[0]
    shim = contextlib.nullcontext()
    if ctx.backend == "arango":
        original = type(ctx.raw)._delete_edges_by_connector_id
        calls: list[int] = []

        async def grant(graph_for: Callable[[str], IGraphDBProvider]) -> None:
            try:
                assert await graph_for(a).batch_create_edges(
                    [{"from_id": w.k("A", "active"), "from_collection": W.USERS, "to_id": late, "to_collection": W.RECORDS,
                      "type": "USER", "role": "READER", "createdAtTimestamp": W.RECENT, "updatedAtTimestamp": W.RECENT}],
                    W.PERMISSION)
            except GraphWriteError:  # the sync's own failure, not the delete's
                assert not await exists(graph_for(a), W.RECORDS, late), "a grant into a record that is there was refused"

        async def flaky_pass(self: Any, txn: str | None, connector_id: str, edge_collections: list[str]) -> tuple[int, list[str]]:  # noqa: ANN401
            calls.append(1)
            if len(calls) == 1:
                removed, failed = await original(self, txn, connector_id, [c for c in edge_collections if c != W.PERMISSION])
                return removed, [*failed, W.PERMISSION]
            result = await original(self, txn, connector_id, edge_collections)
            ctx.aside(grant)
            return result
        shim = patch.object(type(ctx.raw), "_delete_edges_by_connector_id", flaky_pass)
    with shim, ctx.timed("delete"):
        result = await g.delete_connector_instance(app, a)
    assert result.get("success"), result
    for key in [*sample(records, ctx.scale), late]:
        assert not await exists(g, W.RECORDS, key), f"records/{key} is still there"
        same(await touching(g, W.RECORDS, key), [])
    same(await touching(g, W.APPS, app), [])


# ---- trash -----------------------------------------------------------------------------------------------------------

async def trash_walk(ctx: Ctx, w: World) -> None:
    """The purge walk lists the due records and counts the held ones; a live PARENT_CHILD record child makes it
    liveHeld; a child that is not a record holds nothing; a deleting connector's, too recent and out-of-attempts
    records are left out."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    listed: list[str] = []
    held, live_held, pages = 0, set(), 0
    after = None
    with ctx.timed("walk"):
        while True:
            page = await g.get_purgeable_trashed_records(a, W.CUTOFF, after=after, limit=ctx.scale.page, max_attempts=5)
            pages += 1
            listed += [r["id"] for r in page["records"]]
            held += page["held"]
            live_held |= set(page["liveHeld"])
            if page["next"] is None:
                break
            assert after is None or tuple(page["next"]) > tuple(after), "the walk's cursor went back"
            after = tuple(page["next"])
            assert pages < 1_000_000
    bulk = list(w.bulk.get(("A", "t-bulk"), []))
    expected = {w.k("A", "t-old"), w.k("A", "t-held-child"), w.k("A", "t-nonrec"), *bulk}
    assert len(listed) == len(set(listed)), "a record was listed twice"
    same(set(listed), expected)
    assert held == 2 + (1 if bulk else 0), f"held {held}"
    assert live_held == {w.k("A", "t-liveheld")}


async def trash_purge_failure(ctx: Ctx, w: World) -> None:
    """A failed purge is counted, with its error and time, on trashed records only."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    old, live = w.k("A", "t-old"), w.k("A", "t-live-child")
    assert await g.record_purge_failure([old, live], a, "boom", failed_at=W.OLD + 50) == 1
    doc = await g.get_document(old, W.RECORDS, raise_on_error=True)
    same((doc.get("purgeAttempts"), doc.get("purgeLastError"), doc.get("purgeLastFailedAt")), (1, "boom", W.OLD + 50))
    assert (await g.get_document(live, W.RECORDS, raise_on_error=True)).get("purgeAttempts") is None
    assert await g.record_purge_failure([old], a, "again", failed_at=W.OLD + 60) == 1
    same((await g.get_document(old, W.RECORDS, raise_on_error=True)).get("purgeAttempts"), 2)


async def trash_reset_stuck(ctx: Ctx, w: World) -> None:
    """Out of attempts and failed before the cutoff (or with no failure time): back to 0, up to the limit; the
    error stays."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    same(await g.reset_stuck_purges(a, 5, W.CUTOFF, limit=1), 1)
    same(await g.reset_stuck_purges(a, 5, W.CUTOFF, limit=10), 1)
    same(await g.reset_stuck_purges(a, 5, W.CUTOFF, limit=10), 0)
    attempts = {n: (await g.get_document(w.k("A", n), W.RECORDS, raise_on_error=True)).get("purgeAttempts")
                for n in ("s-a", "s-b", "s-c", "s-d", "s-live", "s-undated")}
    same(attempts, {"s-a": 0, "s-b": 0, "s-c": 5, "s-d": 4, "s-live": 5, "s-undated": 5})
    assert (await g.get_document(w.k("A", "s-a"), W.RECORDS, raise_on_error=True)).get("purgeLastError") == "e"


async def trash_backfill(ctx: Ctx, w: World) -> None:
    """Only trashed records of the type and reasons without a deletion time get one: their update time."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    same(await g.backfill_trash_timestamps(a, record_type="FILE", reasons=["r1"], limit=1), 1)
    same(await g.backfill_trash_timestamps(a, record_type="FILE", reasons=["r1"], limit=10), 1)
    same(await g.backfill_trash_timestamps(a, record_type="FILE", reasons=["r1"], limit=10), 0)
    got = {n: await g.get_document(w.k("A", n), W.RECORDS, raise_on_error=True)
           for n in ("b-a", "b-a2", "b-type", "b-reason", "b-live", "b-dated")}
    same((got["b-a"].get("deletedAtTimestamp"), got["b-a"].get("deleteSource")), (W.OLD + 9, "SYSTEM"))
    same(got["b-a2"].get("deletedAtTimestamp"), W.OLD + 8)
    same({n: d.get("deletedAtTimestamp") for n, d in got.items() if n not in ("b-a", "b-a2")},
         {"b-type": None, "b-reason": None, "b-live": None, "b-dated": W.OLD + 3})


async def _batches(call: Callable[[], Awaitable[int]]) -> int:
    total = 0
    for _ in range(100_000):
        n = await call()
        if n == 0:
            return total
        total += n
    raise AssertionError("no end")


async def trash_reset_stuck_bulk(ctx: Ctx, w: World) -> None:
    """Batches of the reset reach every stuck record once (the batch size is the scale's page)."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    keys = w.keys_like("A", W.RECORDS, "bulk-sb-")
    with ctx.timed("reset"):
        total = await _batches(lambda: g.reset_stuck_purges(a, 5, W.CUTOFF, limit=ctx.scale.page))
    same(total, len(keys))
    for key in sample(keys, ctx.scale, keep=50):
        same((await g.get_document(key, W.RECORDS, raise_on_error=True)).get("purgeAttempts"), 0)


async def trash_backfill_bulk(ctx: Ctx, w: World) -> None:
    """Batches of the backfill stamp every record once, with its update time."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    keys = w.keys_like("A", W.RECORDS, "bulk-bb-")
    with ctx.timed("backfill"):
        total = await _batches(lambda: g.backfill_trash_timestamps(a, record_type="FILE", reasons=["r1"],
                                                                   limit=ctx.scale.page))
    same(total, len(keys))
    for key in sample(keys, ctx.scale, keep=50):
        same((await g.get_document(key, W.RECORDS, raise_on_error=True)).get("deletedAtTimestamp"),
             w.doc("A", W.RECORDS, key)["updatedAtTimestamp"])


def _dangling_parent(w: World) -> None:
    W.record(w, "A", "t-dangling", isDeleted=True, deletedAtTimestamp=W.OLD + 8)


async def trash_purge(ctx: Ctx, w: World) -> None:
    """The purge removes what is due and keeps the rest: a parent with a record child (trashed or live), a deleting
    connector's, a too recent and an out-of-attempts record stay. A containment edge to a record that is gone holds
    nothing, in the walk and in the purge alike (where the store can hold such an edge)."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    k = lambda name: w.k("A", name)  # noqa: E731
    with contextlib.suppress(Exception):     # a store that refuses an edge to a missing node holds none
        await g.batch_create_edges([{"from_id": k("t-dangling"), "from_collection": W.RECORDS, "to_id": k("t-ghost"),
                                     "to_collection": W.RECORDS, "relationshipType": "PARENT_CHILD",
                                     "createdAtTimestamp": W.OLD, "updatedAtTimestamp": W.OLD}], W.NODE_RELATIONS)
    listed: list[str] = []
    after = None
    while True:
        page = await g.get_purgeable_trashed_records(a, W.CUTOFF, after=after, limit=100, max_attempts=5)
        listed += [r["id"] for r in page["records"]]
        if page["next"] is None:
            break
        after = tuple(page["next"])
    assert k("t-dangling") in listed, "the walk counts a dangling child as holding"
    names = ["t-old", "t-held", "t-liveheld", "t-nonrec", "t-deleting", "t-new", "t-stuck", "t-dangling"]
    with ctx.timed("purge"):
        res = await g.purge_trashed_records([k(n) for n in names], a, W.CUTOFF, max_attempts=5)
    purged = {r["id"] for r in res["purged"]}
    same(purged, {k("t-old"), k("t-nonrec"), k("t-dangling")})
    same(set(res["kept"]), {k(n) for n in names} - purged)
    for key in purged:
        assert not await exists(g, W.RECORDS, key), f"records/{key} is still there"
    assert await exists(g, W.RECORDS, k("t-held-child")) and await exists(g, W.RECORDS, k("t-live-child"))


# ---- full-sync unlink ------------------------------------------------------------------------------------------------

def _unlink_extras(w: World) -> None:
    """A grant and a child edge on a record outside the window: the unlink takes the grant only."""
    W.grant(w, "A", (W.USERS, w.k("A", "active")), (W.RECORDS, w.k("A", "fs-old")))
    W.child_of(w, "A", w.k("A", "fs-old"), w.k("A", "fs-thread-rec"))


async def full_sync_unlink(ctx: Ctx, w: World) -> None:
    """After a full sync, the nodes it missed inside the window lose their full-sync edges (the nodes and their type
    edges stay), those outside the window lose only their grants, and what it saw keeps everything."""
    from app.services.graph_db.common.full_sync_unlink import FULL_SYNC_EDGE_COLLECTIONS

    g = ctx.graph(w.orgs["A"])
    app, seen = w.k("A", "app"), W.full_sync_seen(w)
    k = lambda name: w.k("A", name)  # noqa: E731
    with ctx.timed("unlink"):
        removed, ok = await g.unlink_nodes_missed_by_full_sync(
            app, {W.RECORDS: sorted(seen)}, window_start_ms=W.OLD + 100, windowed_group_types={"SLACK_THREAD"})
    assert ok and removed > 0, (removed, ok)
    for name in ("fs-parent", "fs-gone"):
        left = [t for t in await touching(g, W.RECORDS, k(name)) if t.split(":")[0] in FULL_SYNC_EDGE_COLLECTIONS]
        same(left, [])
        assert await exists(g, W.RECORDS, k(name)), f"{name} went: the unlink removes edges only"
    assert await has_edge(g, W.IS_OF_TYPE, (W.RECORDS, k("fs-gone")), (W.FILES, k("fs-gone"))), "a type edge went"
    old = await touching(g, W.RECORDS, k("fs-old"))
    assert not [t for t in old if t.startswith(f"{W.PERMISSION}:")], f"a grant outside the window stayed: {old}"
    assert await has_edge(g, W.NODE_RELATIONS, (W.RECORDS, k("fs-old")), (W.RECORDS, k("fs-thread-rec"))), (
        "structure outside the window went")
    assert await has_edge(g, W.PERMISSION, (W.USERS, k("active")), (W.RECORDS, k("fs-granted"))), "a seen record lost its grant"


# ---- taxonomy --------------------------------------------------------------------------------------------------------

def _taxonomy_extras(w: World) -> None:
    """A topic only a user links (not a record)."""
    t = w.node("A", W.TOPICS, w.k("A", "topic-userlink"), name="userlink", orgId=w.orgs["A"], createdAtTimestamp=W.OLD,
               updatedAtTimestamp=W.OLD)
    w.edge("A", W.TO_TOPIC, (W.USERS, w.k("A", "active")), (W.TOPICS, t), createdAtTimestamp=W.OLD)


async def taxonomy_reaper(ctx: Ctx, w: World) -> None:
    """``delete_unlinked_taxonomy_nodes`` deletes the org's given taxonomy nodes no record links, with every edge around
    them (a hierarchy edge too) and their aliases; a record-linked node, a merge loser and its winner, another org's node
    and a node that a link edge from a gone record still names stay."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    k = lambda name: w.k("A", name)  # noqa: E731
    await g.add_taxonomy_aliases(W.TOPICS, k("topic-lone"), [f"{w.ns} Lone"], [f"{w.ns} lone"], org_id=a)
    ghost_linked = k("topic-new")
    with contextlib.suppress(Exception):     # a store that refuses an edge to a missing node holds none
        await g.batch_create_edges([{"from_id": k("ghost-rec"), "from_collection": W.RECORDS, "to_id": ghost_linked,
                                     "to_collection": W.TOPICS, "createdAtTimestamp": W.OLD}], W.TO_TOPIC)
    ghost_held = bool(await g.keys_with_edges(W.TOPICS, [ghost_linked], match=[EdgeSpec(W.TO_TOPIC, "in", W.RECORDS)]))
    own = [k(n) for n in ("topic-lone", "topic-linked", "topic-winner", "topic-loser", "topic-userlink")] + [ghost_linked]
    other = w.k("B", "topic-lone")
    with ctx.timed("reap"):
        n = await g.delete_unlinked_taxonomy_nodes(a, {W.TOPICS: [*own, other], W.SUB1: [k("sub1-lone")]})
    gone = {k("topic-lone"), k("topic-userlink"), k("sub1-lone")} | (set() if ghost_held else {ghost_linked})
    same(n, len(gone))
    for key in own:
        same((key, await exists(g, W.TOPICS, key)), (key, key not in gone))
    assert await exists(ctx.graph(w.orgs["B"]), W.TOPICS, other), "another org's node went"
    assert not await exists(g, W.SUB1, k("sub1-lone"))
    same(await touching(g, W.SUB1, k("sub1-lone")), [])
    same(await touching(g, W.TOPICS, k("topic-userlink")), [])
    assert await exists(g, W.CATEGORIES, k("cat-linked"))
    if ctx.backend == "neo4j":
        rows = await ctx.raw.client.execute_query(  # type: ignore[attr-defined]
            "MATCH (x:TaxonomyAlias) WHERE x.orgId = $o AND x.normalized = $n RETURN count(x) AS c",
            parameters={"o": a, "n": f"{w.ns} lone"})
        same(rows[0]["c"], 0)


# ---- agents ----------------------------------------------------------------------------------------------------------

async def agent_purge(ctx: Ctx, w: World) -> None:
    """A deleted agent goes with the knowledge, toolset, MCP server and tools only it holds; what another agent holds
    stays; a live agent is not purged."""
    from app.agents.agent_purge import purge_agent

    a = w.orgs["A"]
    g = ctx.graph(a)
    k = lambda name: w.k("A", name)  # noqa: E731
    assert await purge_agent(g, a, k("ag-kept")) is None
    with ctx.timed("purge"):
        counts = await purge_agent(g, a, k("ag-gone"))
    assert counts is not None and counts[W.AGENTS] == 1, counts
    gone = [(W.AGENTS, "ag-gone"), (W.KNOWLEDGE, "ag-k-own"), (W.TOOLSETS, "ag-ts-own"), (W.TOOLS, "ag-tool-own"),
            (W.MCP, "ag-mcp-own"), (W.TOOLS, "ag-tool-mcp")]
    for coll, name in gone:
        assert not await exists(g, coll, k(name)), f"{coll}/{name} is still there"
        same(await touching(g, coll, k(name)), [])
    for coll, name in [(W.AGENTS, "ag-kept"), (W.KNOWLEDGE, "ag-k-shared"), (W.TOOLSETS, "ag-ts-kept"),
                       (W.TOOLS, "ag-tool-shared")]:
        assert await exists(g, coll, k(name)), f"{coll}/{name} went"
    assert await has_edge(g, W.TOOLSET_TOOL, (W.TOOLSETS, k("ag-ts-kept")), (W.TOOLS, k("ag-tool-shared")))


async def knowledge_cleanup(ctx: Ctx, w: World) -> None:
    """A deleted knowledge base leaves every knowledge source's limit; a source left with no limit goes."""
    import json

    from app.agents.knowledge_cleanup import drop_from_agent_knowledge

    g = ctx.graph(w.orgs["A"])
    k = lambda name: w.k("A", name)  # noqa: E731
    with ctx.timed("cleanup"):
        got = await drop_from_agent_knowledge(g, k("kb-gone"))
    same(got, {"edited": 1, "removed": 1})
    same(json.loads((await g.get_document(k("kn-two"), W.KNOWLEDGE, raise_on_error=True))["filters"]),
         {"recordGroups": [k("kb-kept")], "records": []})
    assert not await exists(g, W.KNOWLEDGE, k("kn-only"))
    same(json.loads((await g.get_document(k("kn-other"), W.KNOWLEDGE, raise_on_error=True))["filters"]),
         {"recordGroups": [k("kb-kept")]})


# ---- late writes -----------------------------------------------------------------------------------------------------

async def late_write_records(ctx: Ctx, w: World) -> None:
    """The late-write sweep removes the records a sync wrote for a connector already gone, through the record delete
    (hard, a trashed one too), with their type nodes and edges. Nothing of the org's own connector is touched. The
    processor's event publishing is stubbed (its unit tests cover it); the graph delete is the real one."""
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.connectors.core.base.data_processor.data_source_entities_processor import (
        DataSourceEntitiesProcessor,
    )
    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.connectors.services.late_write_sweep import LateWriteSweeper

    a = w.orgs["A"]
    g = ctx.graph(a)
    k = lambda name: w.k("A", name)  # noqa: E731
    log = logging.getLogger("cleanup-contract-late")
    processor = DataSourceEntitiesProcessor(log, GraphDataStore(log, g), SimpleNamespace())
    processor.org_id = a

    async def processor_for(org: str) -> DataSourceEntitiesProcessor:
        assert org == a
        return processor

    sweeper = LateWriteSweeper(logger=log, graph_provider=g, config_service=SimpleNamespace(), lock=SimpleNamespace(),
                               processor_for=processor_for)
    stubs = {"_publish_with_commit": True, "_publish_delete_events": [], "_publish_record_titles": None,
             "_remember_deleted_code_files": None}
    with contextlib.ExitStack() as stack, ctx.timed("sweep"):
        for name, answer in stubs.items():
            if hasattr(processor, name):         # the publishing steps this checkout's processor has
                stack.enter_context(patch.object(processor, name, AsyncMock(return_value=answer)))
        deleted = await sweeper._delete_late_records(a, k("late-app"))
    assert deleted >= 2, deleted
    for name in ("late-live", "late-trashed"):
        assert not await exists(g, W.RECORDS, k(name)), f"{name} is still there"
        assert not await exists(g, W.FILES, k(name)), f"the type node of {name} is still there"
        same(await touching(g, W.RECORDS, k(name)), [])
    assert await exists(g, W.APPS, k("app")) and await exists(g, W.USERS, k("active"))


LATE_KINDS = (W.RECORD_GROUPS, W.GROUPS, W.ROLES, W.SOURCE_ACCOUNTS)


def _late_nodes(w: World) -> None:
    """What a sync writes beside its records, for a connector whose app is gone and for the org's own connector."""
    oid, person = w.orgs["A"], (W.USERS, w.k("A", "active"))
    times = {"createdAtTimestamp": W.OLD, "updatedAtTimestamp": W.OLD}
    w.node("A", W.TEAMS, f"all_{oid}", name="All", orgId=oid, createdBy=person[1], **times)
    for connector, count in ((w.k("A", "late-app"), 3), (w.k("A", "app"), 1)):
        common = {"orgId": oid, "connectorId": connector, **times}
        for i in range(count):
            k = lambda kind, i=i, c=connector: f"{c}-{kind}-{i}"  # noqa: E731
            space = w.node("A", W.RECORD_GROUPS, k("space"), groupName="space", groupType="SLACK_CHANNEL",
                           connectorName=W.CONNECTOR_NAME, **common)
            readers = w.node("A", W.GROUPS, k("readers"), name="readers", **common)
            role = w.node("A", W.ROLES, k("role"), name="role", externalRoleId=k("role"),
                          connectorName=W.CONNECTOR_NAME, **common)
            account = w.node("A", W.SOURCE_ACCOUNTS, k("account"), sourceUserId=k("account"), state="listed",
                             email="someone@example.com", fullName="Some One", **common)
            W.grant(w, "A", person, (W.GROUPS, readers))
            W.grant(w, "A", person, (W.ROLES, role))
            W.grant(w, "A", (W.SOURCE_ACCOUNTS, account), (W.RECORD_GROUPS, space))
            W.grant(w, "A", (W.GROUPS, readers), (W.RECORD_GROUPS, space), kind="GROUP")


async def late_write_nodes(ctx: Ctx, w: World) -> None:
    """The late-write sweep removes, page by page and with their edges, the record groups, user groups, roles, sync
    points and source accounts a sync wrote for a connector already gone, its memberships and its sign-in link. A sync
    cannot write the app back either. The org's own connector keeps all of these."""
    import logging
    from types import SimpleNamespace

    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.connectors.services import late_write_sweep

    a = w.orgs["A"]
    g = ctx.graph(a)
    gone, live, person = w.k("A", "late-app"), w.k("A", "app"), w.k("A", "active")
    async def sync_points(connector: str) -> int:
        return len(await g.get_nodes_by_filters(W.SYNC_POINTS, {"connectorId": connector}, return_fields=["syncPointKey"], raise_on_error=True))

    for connector in (gone, live):
        for i in range(3):                             # as a sync writes them; a full sync carries the last one over
            await g.upsert_sync_point(f"{connector}/cursor-{i}", {"orgId": a, "connectorId": connector, "syncDataPointType": "records",
                                                                  **({"keepOnFullSync": True} if i == 2 else {})}, W.SYNC_POINTS)
        await g.ensure_app_membership(person, W.USERS, connector, is_external=False, source_user_id="s1")
        await g.upsert_authenticated_as(person, f"{connector}-account-0", connector, a, target_collection=W.SOURCE_ACCOUNTS)
    log = logging.getLogger("cleanup-contract-late")
    async with GraphDataStore(log, g).transaction() as tx:
        for connector in (gone, live):
            await tx.ensure_team_app_edge(connector, a)
    assert not await exists(g, W.APPS, gone), "the sync wrote the app of a deleted connector back"
    sweeper = late_write_sweep.LateWriteSweeper(logger=log, graph_provider=g, config_service=SimpleNamespace(),
                                                lock=SimpleNamespace(), processor_for=None)
    with patch.object(late_write_sweep, "_DELETE_BATCH", ctx.scale.page), ctx.timed("sweep"):
        removed, left = await sweeper._sweep_pass({"recordGroupIds": []}, a, gone)
    assert removed >= 3 * len(LATE_KINDS) + 3 and left == 0, (removed, left)
    same((await sync_points(gone), await sync_points(live)), (0, 3))
    for coll in LATE_KINDS:
        rows = await g.get_nodes_by_filters(coll, {"connectorId": gone}, return_fields=["_key"], raise_on_error=True)
        same(rows, [])
        assert len(w.keys("A", coll)) == 4 and await exists(g, coll, next(k for k in w.keys("A", coll) if k.startswith(live)))
    kept = [e for e in await touching(g, W.USERS, person) if gone in e or live in e]
    assert not [e for e in kept if gone in e], kept
    same({e.split(":")[0] for e in kept}, {W.PERMISSION, W.USER_APP, W.AUTHENTICATED_AS})
    same(await touching(g, W.APPS, gone), [])
    assert await has_edge(g, W.USER_APP, (W.TEAMS, f"all_{a}"), (W.APPS, live))
    with ctx.timed("again"):
        same(await sweeper._sweep_pass({"recordGroupIds": []}, a, gone), (0, 0))
    await g.delete_nodes_and_edges([f"all_{a}"], W.TEAMS)      # its key does not start with the world's prefix
    await g.delete_sync_points_by_connector_id(live)
    await g.remove_sync_point(f"{live}/cursor-2", W.SYNC_POINTS)


# ---- people and accounts of a CRM connector ---------------------------------------------------------------------------

def _crm(w: World) -> None:
    """Accounts, contacts and leads as the CRM connectors write them. Org A's Salesforce connector is gone, its demo
    connector is not; org B has a Salesforce connector, turned off, and an account of one that is gone."""
    times = {"createdAtTimestamp": W.OLD, "updatedAtTimestamp": W.OLD}

    def account(org: str, name: str, *, group: str | None = None, owner: bool = True) -> str:
        key = w.node(org, W.ORGS, w.k(org, name), name=name, accountType="enterprise", isActive=True, isExternal=True,
                     phone="+1 555 0100", website="https://client.example", industry="Retail", **times,
                     **({"parentOrgId": w.orgs[org]} if owner else {}))
        for link in (W.PROSPECT, W.CUSTOMER):
            w.edge(org, link, (W.ORGS, w.orgs[org]), (W.ORGS, key), externalId=name, **times)
        if group:
            w.edge(org, W.DEAL_OF, (W.RECORD_GROUPS, group), (W.ORGS, key), **times)
        return key

    def person(org: str, name: str, link: str | None, *, of: str | None = None, owner: bool = True) -> str:
        key = w.node(org, W.PEOPLE, w.k(org, name), email=f"{w.k(org, name)}@client.example", fullName=name,
                     phone="+1 555 0101", **times, **({"orgId": w.orgs[org]} if owner else {}))
        if link:
            w.edge(org, link, (W.ORGS, w.orgs[org]), (W.PEOPLE, key), externalId=name, **times)
        if of:
            w.edge(org, W.MEMBER_OF, (W.PEOPLE, key), (W.ORGS, of), title="CTO", **times)
        return key

    for org, connector_type in (("A", "Demo"), ("B", "Salesforce")):
        crm = w.node(org, W.APPS, w.k(org, "crm"), name="crm", type=connector_type, appGroup=connector_type, scope="team",
                     isActive=False, orgId=w.orgs[org], createdBy=w.k(org, "active"), **times)
        w.edge(org, W.ORG_APP, (W.ORGS, w.orgs[org]), (W.APPS, crm), createdAtTimestamp=W.OLD)
        group = w.node(org, W.RECORD_GROUPS, w.k(org, "crm-group"), groupName="live", groupType="SALESFORCE_ORG",
                       connectorName="SALESFORCE", connectorId=crm, orgId=w.orgs[org], **times)
        person(org, "contact-live", W.CONTACT, of=account(org, "account-live", group=group))
        account(org, "account-gone")
        W.record(w, org, "crm-doc")
    gone = w.k("A", "account-gone")
    for i in range(3):                                                            # more than one page
        person("A", f"contact-gone-{i}", W.CONTACT, of=gone)
        account("A", f"account-gone-{i}")
    person("A", "lead-gone", W.LEAD, owner=False)                                  # written before nodes named their org
    account("A", "account-gone-old", owner=False)
    named = account("A", "account-named")                                          # a document names the company
    w.edge("A", W.ENTITY_RELATIONS, (W.RECORDS, w.k("A", "crm-doc")), (W.ORGS, named), edgeType="MENTIONS", **times)
    granted = person("A", "contact-granted", W.CONTACT, of=gone)                   # another connector's collaborator
    W.grant(w, "A", (W.PEOPLE, granted), (W.RECORDS, w.k("A", "crm-doc")))
    person("A", "collaborator", None)                                              # never a contact
    w.node("A", W.ORGS, w.k("A", "company"), name="company", accountType="enterprise", isActive=True, isExternal=True,
           parentOrgId=w.orgs["A"], **times)                                       # never an account


async def crm_orphans(ctx: Ctx, w: World) -> None:
    """The CRM sweep takes the accounts no connector syncs, and the contacts and leads of an org without a Salesforce
    connector. One still used stays without its CRM links and the fields only a CRM writes."""
    from app.services.janitor.tasks import crm_orphans as crm

    if not ctx.partitioned:        # a contact of both orgs, from before a person named its org
        times = {"createdAtTimestamp": W.OLD, "updatedAtTimestamp": W.OLD}
        shared = w.node("A", W.PEOPLE, w.k("A", "shared"), email=f"{w.k('A', 'shared')}@client.example", phone="+1 555 0102", **times)
        assert await ctx.graph(w.orgs["A"]).batch_upsert_nodes([w.doc("A", W.PEOPLE, shared)], W.PEOPLE)
        for org in ("A", "B"):
            assert await ctx.graph(w.orgs[org]).batch_create_edges([{
                "from_id": w.orgs[org], "from_collection": W.ORGS, "to_id": shared, "to_collection": W.PEOPLE, **times}], W.CONTACT)

    async def run(org: str, *, dry_run: bool = False) -> tuple[int, int]:
        deleted = kept = 0
        for kind in crm.KINDS:
            after: str | None = None
            while True:
                page = await crm.sweep_page(ctx.graph(w.orgs[org]), w.orgs[org], kind, after, limit=ctx.scale.page, dry_run=dry_run)
                deleted, kept, after = deleted + page.deleted, kept + page.kept, page.next_key
                if after is None:
                    break
        return deleted, kept

    async def left(org: str, coll: str) -> set[str]:
        return {k.split("-", 1)[1] for k in w.keys(org, coll) if k != w.orgs[org] and await exists(ctx.graph(w.orgs[org]), coll, k)}

    a, b = ctx.graph(w.orgs["A"]), ctx.graph(w.orgs["B"])
    before = {(org, coll): await left(org, coll) for org in w.orgs for coll in (W.PEOPLE, W.ORGS)}
    expected = (9, 2 if ctx.partitioned else 3)
    same(await run("A", dry_run=True), expected)
    same({(org, coll): await left(org, coll) for org in w.orgs for coll in (W.PEOPLE, W.ORGS)}, before)
    with ctx.timed("sweep"):
        same(await run("A"), expected)

    same(await left("A", W.PEOPLE), {"contact-granted", "collaborator"} | (set() if ctx.partitioned else {"shared"}))
    same(await left("A", W.ORGS), {"account-live", "account-named", "company", "account-gone-old"})
    assert await exists(a, W.ORGS, w.orgs["A"]), "the org's own node is never an account"
    granted, named, live = w.k("A", "contact-granted"), w.k("A", "account-named"), w.k("A", "account-live")
    same([e.split(":")[0] for e in await touching(a, W.PEOPLE, granted)], [W.PERMISSION])
    same([e.split(":")[0] for e in await touching(a, W.ORGS, named)], [W.ENTITY_RELATIONS])
    person, account = await a.get_document(granted, W.PEOPLE, raise_on_error=True), await a.get_document(named, W.ORGS, raise_on_error=True)
    same((person.get("phone"), person["email"]), (None, w.doc("A", W.PEOPLE, granted)["email"]))
    same([account.get(f) for f in ("phone", "website", "industry", "name")], [None, None, None, "account-named"])
    same({e.split(":")[0] for e in await touching(a, W.ORGS, live)}, {W.PROSPECT, W.CUSTOMER, W.DEAL_OF})
    same((await a.get_document(live, W.ORGS, raise_on_error=True))["phone"], "+1 555 0100")
    same((await a.get_document(w.k("A", "collaborator"), W.PEOPLE, raise_on_error=True))["phone"], "+1 555 0101")
    same(await run("A"), (0, 0))

    same(await run("B"), (0, 0))                                     # a Salesforce connector is left: its contacts may hang on any account
    same(await left("B", W.ORGS), {"account-live", "account-gone"})
    same(await left("B", W.PEOPLE), {"contact-live"})
    if not ctx.partitioned:
        assert await has_edge(b, W.CONTACT, (W.ORGS, w.orgs["B"]), (W.PEOPLE, w.k("A", "shared")))
        same((await a.get_document(w.k("A", "shared"), W.PEOPLE, raise_on_error=True))["phone"], "+1 555 0102")
    await b.delete_nodes_and_edges([w.k("B", "crm-group")], W.RECORD_GROUPS)
    await b.delete_nodes_and_edges([w.k("B", "crm")], W.APPS)
    same((await run("B"))[0], 3 if ctx.partitioned else 4)
    same(await left("B", W.ORGS) | await left("B", W.PEOPLE), set())
    await a.delete_nodes_and_edges([w.k("A", "crm-group")], W.RECORD_GROUPS)
    await a.delete_nodes_and_edges([w.k("A", "crm")], W.APPS)          # the last one that could still write an old account's owner
    same(await run("A"), (2, 0))
    same(await left("A", W.ORGS), {"account-named", "company"})


def _crm_doc(w: World) -> None:
    W.record(w, "A", "crm-doc")


async def crm_comes_back(ctx: Ctx, w: World) -> None:
    """A Salesforce connector is removed and the same Salesforce connected again, with the CRM sweep while none is connected
    or before the new one wrote anything (then it takes nothing). The new one's sync takes a contact of the same date for
    unchanged, and still ends with everything the first one had: also for a contact and a lead who may read another
    connector's file, and for a company that a document names."""
    import logging
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.connectors.core.base.data_store.graph_data_store import GraphDataStore
    from app.connectors.sources.salesforce.connector import (
        SalesforceAccount,
        SalesforceConnector,
    )
    from app.connectors.sources.salesforce.sight import Sight
    from app.services.janitor.tasks import crm_orphans as crm

    org, doc = w.orgs["A"], w.k("A", "crm-doc")
    g, log = ctx.graph(org), logging.getLogger("cleanup-contract-crm")
    times = {"createdAtTimestamp": W.OLD, "updatedAtTimestamp": W.OLD}
    dates = {"CreatedDate": "2026-01-01T00:00:00.000+0000", "LastModifiedDate": "2026-01-01T00:00:00.000+0000"}
    company, other = f"Acme {w.k('A', 'co')}", f"Beta {w.k('A', 'co')}"
    emails = {name: f"{w.k('A', name)}@client.example".lower() for name in ("reader", "colleague", "elsewhere", "lead")}

    async def connect(app: str) -> None:
        assert await g.batch_upsert_nodes([{
            "id": app, "orgId": org, "name": app, "type": "Salesforce", "appGroup": "Salesforce", "scope": "team", "isActive": True,
            "createdBy": w.k("A", "active"), **times}], W.APPS)
        assert await g.batch_create_edges([{
            "from_id": org, "from_collection": W.ORGS, "to_id": app, "to_collection": W.APPS, "createdAtTimestamp": W.OLD}], W.ORG_APP)

    async def sync(app: str) -> None:
        async def on_new_record_groups(rows: list) -> None:
            await g.batch_upsert_nodes([{
                "id": group.id, "orgId": org, "groupName": group.name, "externalGroupId": group.external_group_id,
                "groupType": "SALESFORCE_ORG", "connectorName": "SALESFORCE", "connectorId": app, **times} for group, _ in rows], W.RECORD_GROUPS)

        async def pages(rows: list) -> AsyncIterator[list]:
            yield rows

        salesforce = SalesforceConnector.__new__(SalesforceConnector)
        salesforce.logger, salesforce.connector_name, salesforce.connector_id = log, "SALESFORCE", app
        salesforce.data_entities_processor = SimpleNamespace(org_id=org, on_new_record_groups=on_new_record_groups)
        salesforce.data_store_provider, salesforce._owe_children = GraphDataStore(log, g), AsyncMock()
        salesforce._sight = Sight()
        await salesforce._sync_accounts(pages([
            SalesforceAccount(Id=name, Name=name, Phone="+1 555 0100", **dates) for name in (company, other)]))
        await salesforce._sync_contacts(pages([
            {"Id": name, "Email": email, "FirstName": name, "LastName": "Doe", "Phone": "+1 555 0101", "Title": "CTO",
             "AccountId": other if name == "elsewhere" else company, **dates}
            for name, email in emails.items() if name != "lead"]))
        await salesforce._sync_leads(pages([
            {"Id": "lead", "Email": emails["lead"], "FirstName": "lead", "LastName": "Doe", "Phone": "+1 555 0102", "Company": other, **dates}]))

    async def state() -> dict[str, Any]:
        found: dict[str, Any] = {}
        for person in await g.get_nodes_by_field_in(W.PEOPLE, "email", list(emails.values()), raise_on_error=True):
            node = f"{W.PEOPLE}/{person.get('_key') or person.get('id')}"
            employers = [
                await g.get_document(_other(e, "to").split("/")[-1], W.ORGS, raise_on_error=True)
                for e in await g.get_edges_from_node(node, W.MEMBER_OF, raise_on_error=True)
            ]
            links = [len(await g.get_edges_to_node(node, link, raise_on_error=True)) for link in (W.CONTACT, W.LEAD)]
            found[person["email"]] = (person.get("phone"), *links, sorted((e["name"], e.get("phone")) for e in employers))
        return found

    async def named() -> tuple[int, str | None]:
        """How many nodes the company has, and the phone of the one the document names."""
        nodes = [n for n in await g.get_nodes_by_field_in(W.ORGS, "name", [company], raise_on_error=True) if n.get("isExternal")]
        kept = [n for n in nodes if await has_edge(g, W.ENTITY_RELATIONS, (W.RECORDS, doc), (W.ORGS, n.get("_key") or n.get("id")))]
        return len(nodes), kept[0].get("phone") if kept else None

    async def sweep() -> None:
        for kind in crm.KINDS:
            assert (await crm.sweep_page(g, org, kind, None)).next_key is None

    app = w.k("A", "salesforce-0")
    try:
        await connect(app)
        await sync(app)
        readers = await g.get_nodes_by_field_in(W.PEOPLE, "email", [emails["reader"], emails["lead"]], raise_on_error=True)
        account, = await g.get_nodes_by_field_in(W.ORGS, "name", [company], raise_on_error=True)
        assert await g.batch_create_edges([{
            "from_id": person.get("_key") or person.get("id"), "from_collection": W.PEOPLE, "to_id": doc, "to_collection": W.RECORDS,
            "type": "USER", "role": "READER", **times} for person in readers], W.PERMISSION)
        assert await g.batch_create_edges([{
            "from_id": doc, "from_collection": W.RECORDS, "to_id": account.get("_key") or account.get("id"), "to_collection": W.ORGS,
            "edgeType": "MENTIONS", **times}], W.ENTITY_RELATIONS)
        before = await state()
        same(sorted(before), sorted(emails.values()))
        same(before[emails["reader"]], ("+1 555 0101", 1, 0, [(company, "+1 555 0100")]))
        same(before[emails["lead"]], ("+1 555 0102", 0, 1, []))

        for i, moment in enumerate(("none connected", "connected, nothing written yet"), start=1):
            result = await g.delete_connector_instance(app, org)
            assert result.get("success"), result
            if moment == "none connected":
                await sweep()
                # The job did its work: only who and what is still used is left, without the CRM's part.
                same(await state(), {emails["reader"]: (None, 0, 0, []), emails["lead"]: (None, 0, 0, [])})
                same(await named(), (1, None))
            await connect(app := w.k("A", f"salesforce-{i}"))
            if moment != "none connected":
                await sweep()
                same((await state(), await named()), (before, (1, "+1 555 0100")))
            await sync(app)
            same(await state(), before)
            same(await named(), (1, "+1 555 0100"))
    finally:                                                          # the sync gives its nodes keys of their own
        await g.delete_connector_instance(app, org)
        for coll, field_name, values in ((W.PEOPLE, "email", list(emails.values())), (W.ORGS, "name", [company, other])):
            rows = await g.get_nodes_by_field_in(coll, field_name, values, raise_on_error=True)
            await g.delete_nodes_and_edges([n.get("_key") or n.get("id") for n in rows], coll)


# ---- teams -----------------------------------------------------------------------------------------------------------

async def team_delete_route(ctx: Ctx, w: World) -> None:
    """The route's two calls leave no edge on the team; its members and records stay."""
    g = ctx.graph(w.orgs["A"])
    team = w.k("A", "team")
    await g.delete_all_team_permissions(team)
    await g.delete_nodes_and_edges([team], W.TEAMS)
    assert not await exists(g, W.TEAMS, team)
    same(await touching(g, W.TEAMS, team), [])
    assert await exists(g, W.USERS, w.k("A", "member")) and await exists(g, W.RECORDS, w.k("A", "team-rec"))


async def team_permissions_alone(ctx: Ctx, w: World) -> None:
    """delete_all_team_permissions removes the grants on the team; the team's own grants stay."""
    g = ctx.graph(w.orgs["A"])
    team = w.k("A", "team")
    await g.delete_all_team_permissions(team)
    same(await g.get_edges_to_node(f"{W.TEAMS}/{team}", W.PERMISSION, raise_on_error=True), [])
    assert await has_edge(g, W.PERMISSION, (W.TEAMS, team), (W.RECORDS, w.k("A", "team-rec"))), "the team's grant went"


# ---- conditions ------------------------------------------------------------------------------------------------------

def _probe(ops: list[tuple[str, Any]]) -> Callable[[Ctx, World], Awaitable[None]]:
    """Each operator in a conditional write and in a page read, on every stored shape of the field."""
    async def run(ctx: Ctx, w: World) -> None:
        a = w.orgs["A"]
        g = ctx.graph(a)
        wrong = []
        for i, (op, value) in enumerate(ops):
            cond = Cond("flag", op, value)
            matching = set()
            for name in W.COND_VALUES:
                key = w.k("A", f"cond-{name}")
                stored = {k: v for k, v in w.doc("A", W.TOPICS, key).items() if k != "id"}
                expected = holds(cond, stored)
                if expected:
                    matching.add(key)
                got = await g.update_node_fields_if(key, W.TOPICS, {"probe": i}, [cond])
                if got != expected:
                    wrong.append(f"{op} {value!r} on {name}: {got}, expected {expected}")
            page = await g.get_documents_paginated(W.TOPICS, limit=100, filters={"orgId": a}, sort_field="_key",
                                                   return_fields=["_key"], conditions=[cond], raise_on_error=True)
            read = {d["_key"] for d in page if str(d["_key"]).startswith(w.k("A", "cond-"))}
            if read != matching:
                wrong.append(f"page read {op} {value!r}: {sorted(read)}, expected {sorted(matching)}")
        assert not wrong, "\n".join(wrong)
    return run


def _text_nodes(w: World) -> None:
    W.record(w, "A", "text-greek")
    W.record(w, "A", "text-plain")


async def conditions_text_and_key(ctx: Ctx, w: World) -> None:
    """``contains_text`` reads a word-final Σ and an İ the same in every store, and a condition on ``_key`` or ``id``
    reads the stored key, in a page read and in a conditional write."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    greek, plain = w.k("A", "text-greek"), w.k("A", "text-plain")
    assert await g.update_node_fields_if(greek, W.RECORDS, {"recordName": "ΟΣ İZ"}, [Cond("_key", EQ, greek)])
    assert not await g.update_node_fields_if(plain, W.RECORDS, {"recordName": "x"}, [Cond("_key", EQ, greek)])
    assert await g.update_node_fields_if(plain, W.RECORDS, {"recordName": "Plain"}, [Cond("id", ONE_OF, [plain])])
    stored = {k: {"_key": k, "id": k, "recordName": name} for k, name in ((greek, "ΟΣ İZ"), (plain, "Plain"))}
    wrong = []
    for cond in (Cond("recordName", CONTAINS_TEXT, "Σ"), Cond("recordName", CONTAINS_TEXT, "σ"),
                 Cond("recordName", CONTAINS_TEXT, "iz"), Cond("recordName", CONTAINS_TEXT, "pla"),
                 Cond("_key", CONTAINS_TEXT, greek[-12:]), Cond("_key", EQ, plain), Cond("id", EQ, plain)):
        page = await g.get_documents_paginated(W.RECORDS, limit=1000, filters={"orgId": a}, sort_field="_key",
                                               return_fields=["_key"], conditions=[cond], raise_on_error=True)
        read = {d["_key"] for d in page} & set(stored)
        expected = {k for k, doc in stored.items() if holds(cond, doc)}
        if read != expected:
            wrong.append(f"{cond.field} {cond.op} {cond.value!r}: {sorted(read)}, expected {sorted(expected)}")
    assert not wrong, "\n".join(wrong)


CONDITION_OPS: list[tuple[str, Any]] = [(EQ, "x"), (IS_NULL, None), (NULL_OR_EQ, "x"), (NULL_OR_LE, 5),
                                        (NULL_OR_LE, 4), (ONE_OF, ["x", "y"]), (NOT_TRUE, None)]
#: The operators the cleanup rules added.
NEW_CONDITION_OPS: list[tuple[str, Any]] = [(IS_TRUE, None), (GE, 5), (NOT_NULL, None), (NOT_FALSE, None),
                                            # "X" finds the stored "x" ignoring case; "%" is a literal, not a LIKE wildcard.
                                            (CONTAINS_TEXT, "X"), (CONTAINS_TEXT, "%")]


# ---- primitives ------------------------------------------------------------------------------------------------------

def _hierarchy(w: World) -> None:
    W.record(w, "A", "p-parent")
    W.record(w, "A", "p-child")
    W.record(w, "A", "p-attach")
    W.child_of(w, "A", w.k("A", "p-parent"), w.k("A", "p-child"))
    W.child_of(w, "A", w.k("A", "p-parent"), w.k("A", "p-attach"), kind="ATTACHMENT")


async def primitives(ctx: Ctx, w: World) -> None:
    """The generic primitives every cleanup rule runs on: which nodes have edges of a kind, the other ends, a
    conditional batch update, a conditional delete that takes the node's edges with it, the node collections."""
    g = ctx.graph(w.orgs["A"])
    k = lambda name: w.k("A", name)  # noqa: E731
    users = [k("stub-old"), k("stub-perm"), k("kind"), k("active")]
    to_org = EdgeSpec(W.BELONGS_TO, "out", W.ORGS)
    same(await g.keys_with_edges(W.USERS, users), set(users))
    same(await g.keys_with_edges(W.USERS, users, ignore=[to_org]), {k("stub-perm")})
    same(await g.keys_with_edges(W.USERS, users, match=[EdgeSpec(W.PERMISSION, "out")]), {k("stub-perm")})
    same(await g.keys_with_edges(W.USERS, users, match=[EdgeSpec(W.PERMISSION, "in")]), set())
    same(await g.keys_with_edges(W.TOPICS, [k("topic-lone"), k("topic-linked")], match=[EdgeSpec(W.TO_TOPIC, "in", W.RECORDS)]),
         {k("topic-linked")})
    parents = EdgeSpec(W.NODE_RELATIONS, "out", W.RECORDS, ("PARENT_CHILD",))
    same(await g.keys_with_edges(W.RECORDS, [k("p-parent"), k("p-child")], match=[parents]), {k("p-parent")})
    same(await g.keys_with_edges(W.RECORDS, [k("p-child")], match=[EdgeSpec(W.NODE_RELATIONS, "in", W.RECORDS)]), {k("p-child")})
    both = EdgeSpec(W.NODE_RELATIONS, "out", W.RECORDS, ("PARENT_CHILD", "ATTACHMENT"))
    got = {key: sorted(v) for key, v in (await g.edge_neighbors(W.RECORDS, [k("p-parent"), k("p-child")], match=both)).items()}
    same(got, {k("p-parent"): sorted([f"{W.RECORDS}/{k('p-child')}", f"{W.RECORDS}/{k('p-attach')}"])})
    same(await g.edge_neighbors(W.USERS, [k("stub-perm")], match=EdgeSpec(W.PERMISSION, "out")),
         {k("stub-perm"): [f"{W.RECORDS}/{k('o-rec')}"]})
    stamp = W.OLD + 7
    updated = await g.update_nodes_if(W.USERS, {k("stub-old"): {"updatedAtTimestamp": stamp},
                                                k("active"): {"updatedAtTimestamp": stamp}}, [Cond("isActive", NOT_TRUE)])
    same(set(updated), {k("stub-old")})
    same((await g.get_document(k("stub-old"), W.USERS, raise_on_error=True)).get("updatedAtTimestamp"), stamp)
    assert (await g.get_document(k("active"), W.USERS, raise_on_error=True)).get("updatedAtTimestamp") != stamp
    gone = await g.delete_nodes_if(W.USERS, [k("stub-old"), k("stub-perm"), k("active")], conditions=[Cond("isActive", NOT_TRUE)],
                                   unless_edges=[EdgeSpec()], ignore_edges=[to_org])
    same(set(gone), {k("stub-old")})
    assert not await exists(g, W.USERS, k("stub-old"))
    same(await touching(g, W.USERS, k("stub-old")), [])
    assert await exists(g, W.USERS, k("stub-perm")) and await exists(g, W.USERS, k("active"))
    assert {W.USERS, W.RECORDS, W.TOPICS, W.ORGS, W.FILES} <= set(await g.list_node_collections())


# ---- dangling edges --------------------------------------------------------------------------------------------------

def _classified(w: World) -> None:
    W.record(w, "A", "classified")


async def taxonomy_write_record_deleted(ctx: Ctx, w: World) -> None:
    """A record deleted before its classification is written keeps no taxonomy edge: the write locks the record before any
    edge to a shared taxonomy node, so it fails when the record is gone and nothing it wrote commits. (Deleted after the lock,
    a delete waits on it for the commit and then removes the edges with the record, so there is no window in between: the
    write holds the lock until it commits, and a second connection's delete cannot land mid-write.)"""
    import logging

    from app.models.blocks import SemanticMetadata
    from app.modules.transformers.graphdb import GraphDBTransformer

    a = w.orgs["A"]
    g = ctx.graph(a)
    rec = w.k("A", "classified")
    writer = GraphDBTransformer(g, logging.getLogger("cleanup-contract-classify"))

    await g.delete_nodes_and_edges([rec], W.RECORDS)
    failed = False
    try:
        await writer.write_taxonomy(rec, SemanticMetadata(topics=["linked"]))
    except Exception as e:
        failed = "not found" in str(e)
    assert failed, "the write did not report the deleted record"
    assert not await exists(g, W.RECORDS, rec)
    same(await touching(g, W.RECORDS, rec), [])


async def taxonomy_write_with_a_racing_delete(ctx: Ctx, w: World) -> None:
    """A record deleted while its classification is being written leaves nothing behind. The delete is issued from a second
    connection once the write holds the record (the lock comes before the hub edges). Either the delete lands first and the write
    fails "not found" with nothing committed, or it waits on the lock, the write commits, and the delete then removes the record
    with every edge it has, the taxonomy edges the committed write added included. A delete that meets the store's lock timeout
    or deadlock detection is retried by its caller, as the deletion jobs do.

    Where each backend was observed (throwaway stores): ArangoDB blocks the delete on the writer's lock (two lock timeouts, then it completes after
    the commit). On Neo4j the two transactions deadlock (``Neo.TransientError.Transaction.DeadlockDetected``): the side Neo4j aborts is the writer's, which
    the data store rolls back and retries (the warning "Graph write conflict (attempt 1/6)"), while the delete completes on its first attempt. The
    retried write then fails "not found" (five runs of six; once it completed first and the delete removed it), so what is asserted on Neo4j is that
    the delete needed no retry and that the end state has no record and no edge."""
    import asyncio
    import logging
    import threading

    from app.models.blocks import SemanticMetadata
    from app.modules.transformers.graphdb import GraphDBTransformer

    a = w.orgs["A"]
    g = ctx.graph(a)
    rec = w.k("A", "classified")
    writer = GraphDBTransformer(g, logging.getLogger("cleanup-contract-classify"))
    original = writer._apply_edges      # called once the write holds the record, before its first hub edge
    racing: list[threading.Thread] = []
    done: list[bool] = []
    attempts: list[str] = []
    delete_dispatched = threading.Event()

    async def delete(graph_for: Callable[[str], IGraphDBProvider]) -> None:
        for _ in range(8):
            try:
                delete_dispatched.set()
                await graph_for(a).delete_nodes_and_edges([rec], W.RECORDS)
                done.append(True)
                return
            except Exception as exc:  # the store's conflict error: the caller retries
                attempts.append(type(exc).__name__)
                await asyncio.sleep(1)

    async def apply_while_holding(*args: Any, **kwargs: Any) -> None:  # noqa: ANN401
        if not racing:
            thread = threading.Thread(target=lambda: ctx.aside(delete), daemon=True)
            racing.append(thread)
            thread.start()
            # Hold the write's transaction open until the delete has its own connection and has issued its statement (an event the delete
            # sets just before the call, bounded), then a short settle for that statement to reach the lock: a slow start of the second
            # connection no longer lets the write commit before the delete begins.
            assert await asyncio.to_thread(delete_dispatched.wait, 60), "the delete never started"
            await asyncio.sleep(0.5)
        await original(*args, **kwargs)

    write_failed: list[str] = []
    with patch.object(writer, "_apply_edges", apply_while_holding):
        try:
            await writer.write_taxonomy(rec, SemanticMetadata(topics=["linked"]))
        except Exception as exc:
            write_failed.append(str(exc))
    assert racing, "the write never reached its hub edges"
    racing[0].join(timeout=180)
    assert not racing[0].is_alive() and done, f"the delete did not complete (write: {write_failed}; delete attempts: {attempts})"
    assert all("not found" in m for m in write_failed), f"the write failed for another reason: {write_failed}"
    if ctx.backend == "neo4j":
        assert not attempts, f"the delete is not the side Neo4j's deadlock detection gives way: it retried {attempts}"
    assert not await exists(g, W.RECORDS, rec)
    same(await touching(g, W.RECORDS, rec), [])


async def dangling_edges(ctx: Ctx, w: World) -> None:
    """The dangling-edge sweep removes an edge whose node is gone, once it is older than the cutoff; a newer one and
    every edge whose ends exist stay; a dry run removes nothing. Neo4j never keeps such an edge, so it finds none."""
    a = w.orgs["A"]
    g = ctx.graph(a)
    topic = w.k("A", "topic-linked")
    ghosts = {"ghost-old": W.OLD, "ghost-new": W.RECENT}
    for name, at in ghosts.items():
        await g.batch_create_edges([{"from_id": w.k("A", name), "from_collection": W.RECORDS, "to_id": topic,
                                     "to_collection": W.TOPICS, "createdAtTimestamp": at}], W.TO_TOPIC)
    kept = {name: await has_edge(g, W.TO_TOPIC, (W.RECORDS, w.k("A", name)), (W.TOPICS, topic)) for name in ghosts}
    old_id, new_id = (f"{W.TO_TOPIC}:{W.RECORDS}/{w.k('A', name)}->{W.TOPICS}/{topic}" for name in ghosts)

    async def run(dry_run: bool) -> set[str]:
        found: set[str] = set()
        after = None
        for _ in range(100_000):
            page = await g.delete_dangling_edges(after=after, limit=ctx.scale.page, older_than_ms=W.CUTOFF, dry_run=dry_run)
            found |= {d for d in page["deleted"] if w.ns in d}
            after = page["next"]
            if after is None:
                return found
        raise AssertionError("the sweep did not end")

    expected = {old_id} if kept["ghost-old"] else set()
    with ctx.timed("dry_run"):
        same(await run(True), expected)
    same(await has_edge(g, W.TO_TOPIC, (W.RECORDS, w.k("A", "ghost-old")), (W.TOPICS, topic)), kept["ghost-old"])
    with ctx.timed("sweep"):
        same(await run(False), expected)
    assert not await has_edge(g, W.TO_TOPIC, (W.RECORDS, w.k("A", "ghost-old")), (W.TOPICS, topic))
    same(await has_edge(g, W.TO_TOPIC, (W.RECORDS, w.k("A", "ghost-new")), (W.TOPICS, topic)), kept["ghost-new"])
    assert new_id not in await run(True)
    assert await has_edge(g, W.TO_TOPIC, (W.RECORDS, w.k("A", "o-rec")), (W.TOPICS, topic))
    assert await has_edge(g, W.PERMISSION, (W.USERS, w.k("A", "stub-perm")), (W.RECORDS, w.k("A", "o-rec")))
    await g.batch_delete_edges([{"from_id": w.k("A", "ghost-new"), "from_collection": W.RECORDS, "to_id": topic,
                                 "to_collection": W.TOPICS}], W.TO_TOPIC)


# ---- links -----------------------------------------------------------------------------------------------------------

async def links_live_and_trashed(ctx: Ctx, w: World) -> None:
    """A storage document a live or trashed record names, or a file path, is linked; an unknown one is not."""
    g = ctx.graph(w.orgs["A"])
    ids = [f"{w.ns}docA1", f"{w.ns}docA2", f"{w.ns}docA3", f"{w.ns}nothing"]
    same(await g.get_linked_document_ids(ids, org_id=w.orgs["A"]), set(ids[:3]))


async def links_stay_in_org(ctx: Ctx, w: World) -> None:
    """Only the org's own records link its documents."""
    same(await ctx.graph(w.orgs["A"]).get_linked_document_ids([f"{w.ns}docB1"], org_id=w.orgs["A"]), set())


# ---- the list --------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Scenario:
    name: str
    parts: tuple[str, ...]
    run: Callable[[Ctx, World], Awaitable[None]]
    #: backend ("neo4j", "arango", "postgres" or "*") -> why it fails today; run as a strict xfail.
    known: dict[str, str] = field(default_factory=dict)
    extra: Callable[[World], None] | None = None
    #: Backends whose gap shows only on some runs (the plan decides): a non-strict xfail there.
    flaky: tuple[str, ...] = ()

    def known_for(self, backend: str) -> str | None:
        return self.known.get(backend) or self.known.get("*")


SCENARIOS: tuple[Scenario, ...] = (
    Scenario("orphans_sweep", ("orphans",), orphans_sweep),
    Scenario("orphans_link_meanwhile", ("orphans",), orphans_link_meanwhile),
    Scenario("orphans_skip_nodes_without_org", ("orphans",), orphans_skip_nodes_without_org, extra=_person_without_org),
    Scenario("org_erase", ("org_erase",), org_erase),
    Scenario("org_count_nodes_only", ("org_erase",), org_count_nodes_only),
    Scenario("full_sync_plan", ("full_sync",), full_sync_plan),
    Scenario("full_sync_keep", ("full_sync",), full_sync_keep),
    Scenario("full_sync_without_grants", ("full_sync",), full_sync_without_grants),
    Scenario("full_sync_stays_in_org", ("full_sync",), full_sync_stays_in_org, extra=_other_org_record),
    Scenario("connector_delete_edges", ("full_sync",), connector_delete_edges),
    Scenario("trash_walk", ("trash",), trash_walk),
    Scenario("trash_purge_failure", ("trash",), trash_purge_failure),
    Scenario("trash_reset_stuck", ("stuck",), trash_reset_stuck),
    Scenario("trash_backfill", ("backfill",), trash_backfill),
    Scenario("trash_reset_stuck_bulk", ("stuck_bulk",), trash_reset_stuck_bulk),
    Scenario("trash_backfill_bulk", ("backfill_bulk",), trash_backfill_bulk),
    Scenario("team_delete_route", ("teams",), team_delete_route),
    Scenario("team_permissions_alone", ("teams",), team_permissions_alone),
    Scenario("conditions", ("conditions",), _probe(CONDITION_OPS)),
    Scenario("conditions_new_ops", ("conditions",), _probe(NEW_CONDITION_OPS)),
    Scenario("conditions_text_and_key", ("conditions",), conditions_text_and_key, extra=_text_nodes),
    Scenario("primitives", ("orphans",), primitives, extra=_hierarchy),
    Scenario("links_live_and_trashed", ("links",), links_live_and_trashed),
    Scenario("links_stay_in_org", ("links",), links_stay_in_org),
    Scenario("trash_purge", ("trash",), trash_purge, extra=_dangling_parent),
    Scenario("full_sync_unlink", ("full_sync",), full_sync_unlink, extra=_unlink_extras),
    Scenario("taxonomy_reaper", ("orphans",), taxonomy_reaper, extra=_taxonomy_extras),
    # Listed only where the checkout has an agent purge: the real-store jobs fail on any skip.
    *((Scenario("agent_purge", ("agents",), agent_purge),) if importlib.util.find_spec("app.agents.agent_purge") else ()),
    Scenario("knowledge_cleanup", ("agents",), knowledge_cleanup),
    Scenario("late_write_records", ("late_writes",), late_write_records),
    Scenario("late_write_nodes", (), late_write_nodes, extra=_late_nodes),
    Scenario("crm_orphans", (), crm_orphans, extra=_crm),
    Scenario("crm_comes_back", (), crm_comes_back, extra=_crm_doc),
    Scenario("taxonomy_write_record_deleted", ("orphans",), taxonomy_write_record_deleted, extra=_classified),
    Scenario("taxonomy_write_with_a_racing_delete", ("orphans",), taxonomy_write_with_a_racing_delete, extra=_classified),
    Scenario("dangling_edges", ("orphans",), dangling_edges),
)


# ---- what a driver runs ----------------------------------------------------------------------------------------------

def run_aside(make: Callable[[], Awaitable[tuple[Callable[[str], IGraphDBProvider], Callable[[], Awaitable[None]]]]],
              fn: Callable[[Callable[[str], IGraphDBProvider]], Awaitable[None]]) -> None:
    """``fn`` on a connection of its own (``make``), in another thread with its own loop; blocks until it is done."""
    import asyncio
    import threading

    failure: list[BaseException] = []

    def target() -> None:
        async def go() -> None:
            graph_for, close = await make()
            try:
                await fn(graph_for)
            finally:
                await close()
        try:
            asyncio.run(go())
        except BaseException as exc:
            failure.append(exc)

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(120)
    if t.is_alive():
        raise TimeoutError("the write aside did not finish")
    if failure:
        raise failure[0]


async def play(scenario: Scenario, ctx: Ctx, ns: str) -> None:
    """Build the scenario's world, run it, record the timings (``CLEANUP_CONTRACT_TIMINGS``: a JSON-lines file) and
    remove what it wrote."""
    import json
    import os
    import time

    w = W.make_world(ns, ctx.scale, list(scenario.parts), partitioned=ctx.partitioned)
    if scenario.extra is not None:
        scenario.extra(w)
    outcome = "error"
    try:
        await w.write(ctx)
        start = time.perf_counter()
        try:
            await scenario.run(ctx, w)
            outcome = "pass"
        except AssertionError:
            outcome = "fail"
            raise
        finally:
            ctx.timings["run"] = time.perf_counter() - start
    finally:
        with ctx.timed("teardown"):
            if ctx.wipe is not None:
                await ctx.wipe([ns, *w.orgs.values()])
            else:
                await w.remove(ctx)
        path = os.environ.get("CLEANUP_CONTRACT_TIMINGS")
        if path:
            with open(path, "a", encoding="utf-8") as f:
                f.write(json.dumps({"backend": ctx.backend, "scenario": scenario.name, "scale": ctx.scale.name,
                                    "outcome": outcome, "world": json.loads(w.summary()),
                                    "seconds": {k: round(v, 3) for k, v in ctx.timings.items()}}) + "\n")
