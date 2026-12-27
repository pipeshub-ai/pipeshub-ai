"""Record rows against the permission oracle, and against twins that add only records the viewer cannot open.

The graph is ``tests.support.record_rows_world.RowsGraph``: the real ``check_access`` body fed by the oracle, with a
listing that names unreadable records too. Worlds come from the shared generator (``tests.permissions.gen.proptest``)
at seeds 0, 1, 2 and one more per run (``RECORD_ROWS_SEED``, else the CI run id, else today's date; printed in the test id).
The oracle comparison moves that last seed on to the next world in which somebody can read a document.

Rows, total and groups equal the oracle's documents. A hidden crowd (copies with smaller ids, values before, among
and after, values of its own) changes nothing a viewer sees, page by page. ``groupsTruncated`` and the "too broad" answer
follow readable documents only. A copy pair across connectors with different dates is read in the asked connector. Past
``record_rows_max`` readable documents the answer is "too broad" and the check stops there.
"""

from __future__ import annotations

import datetime
import os
import random
from typing import Any

import pytest

from app.modules.record_rows import engine
from app.modules.record_rows.engine import RowsTooMany, RowsUnavailable
from tests.permissions.gen.proptest import random_world
from tests.permissions.model import Node, Parent, WorldBuilder
from tests.support.record_rows_checks import (
    ask,
    assert_matches_oracle,
    assert_twin_answers_equal,
    bodies,
    oracle_docs,
)
from tests.support.record_rows_world import RowsGraph, answer_view, with_crowd

_FRESH = int(os.environ.get("RECORD_ROWS_SEED") or os.environ.get("GITHUB_RUN_ID") or datetime.datetime.now(tz=datetime.UTC).strftime("%Y%m%d"))
SEEDS = [0, 1, 2, _FRESH]


def _readable_seed(seed: int) -> int:
    """The first seed from ``seed`` on whose world shows some viewer a document. A few worlds rightly show nobody any (an access
    limit that admits no one on both apps, say) and would compare nothing. ``seed`` itself when none is near: the test then fails."""
    for candidate in range(seed, seed + 50):
        world = random_world(random.Random(candidate))
        graph = RowsGraph(world)
        if any(oracle_docs(graph, user, body) for user in world.users() for body in bodies(graph)):
            return candidate
    return seed


@pytest.mark.parametrize("seed", [0, 1, 2, _readable_seed(_FRESH)])
async def test_rows_total_and_groups_equal_the_oracle(seed: int) -> None:
    rng = random.Random(seed)
    checked = 0
    for _ in range(20):  # in about one world in seven no user can read anything: it is checked too, then another is drawn
        world = random_world(rng)
        graph = RowsGraph(world)
        for user in world.users():
            for body in bodies(graph):
                checked += await assert_matches_oracle(graph, user, body)
        if checked:
            break
    assert checked > 0, f"seed {seed}: hollow worlds, nothing readable"


@pytest.mark.parametrize("size", [100, 1_000])
@pytest.mark.parametrize("seed", SEEDS)
async def test_a_hidden_crowd_changes_nothing_a_viewer_sees(seed: int, size: int) -> None:
    world = random_world(random.Random(seed))
    base = RowsGraph(world)
    hidden_total = 0
    for user in world.users():
        twin_world = with_crowd(world, user, size)
        twin = RowsGraph(twin_world)
        hidden_total += len(twin.records) - len(base.records)
        await assert_twin_answers_equal(base, twin, user, bodies(base))
    assert hidden_total > 0, f"seed {seed}: no crowd was placed (hollow twin)"


def _many_groups_world(readable: int, hidden: int) -> tuple[RowsGraph, str]:
    """One viewer granted one open folder of ``readable`` records, beside ``hidden`` restricted records in it."""
    b = WorldBuilder()
    app = b.node(Node("A", "app"))
    u = b.principal("u")
    b.gate(u, app)
    folder = b.node(Node("f", "group", app, "OPEN", parents=(Parent(app),), belongs=(app,)))
    b.grant(u, folder)
    for i in range(readable):
        b.node(Node(f"r{i:05d}", "record", app, "OPEN", parents=(Parent(folder),), belongs=(folder,), inherits=(folder,)))
    for i in range(hidden):
        b.node(Node(f"0zq{i:05d}", "record", app, "RESTRICTED", parents=(Parent(folder),), belongs=(folder,)))
    return RowsGraph(b.build()), u


async def test_limits_and_flags_track_readable_rows_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(engine, "MAX_GROUPS", 2)
    small, u = _many_groups_world(4, 0)
    crowded, _ = _many_groups_world(4, 300)
    assert len(crowded.readable(crowded.ns.id(u), crowded.ns.org)) == len(small.readable(small.ns.id(u), small.ns.org))
    body = {"groupBy": ["mimeType", "month(updatedAt)"], "limit": 3}
    a, b = await ask(small, u, body), await ask(crowded, u, body)
    assert answer_view(a) == answer_view(b)
    assert a["groupsTruncated"] is True and len(a["groups"]) == 2
    # the hidden records hold a value of their own: it is never a group key
    assert all(g["key"]["mimeType"] != "application/x-zq-hidden" for g in b["groups"])
    # "too broad" at the bound: readable documents decide it, the listing's many hidden records do not
    small.record_rows_max = crowded.record_rows_max = 4
    assert answer_view(await ask(small, u, body)) == answer_view(await ask(crowded, u, body))
    small.record_rows_max = crowded.record_rows_max = 3
    for g in (small, crowded):
        with pytest.raises(RowsTooMany) as raised:
            await ask(g, u, body)
        assert raised.value.limit == 3


async def test_too_broad_stops_the_check_once_past_the_bound(monkeypatch: pytest.MonkeyPatch) -> None:
    """More than ``record_rows_max`` readable documents answers "too broad" as soon as that many are admitted,
    whatever the listing holds; the rest is never checked."""
    monkeypatch.setattr(engine, "CHECK_BATCH", 10)
    graph, u = _many_groups_world(200, 400)
    graph.record_rows_max = 25
    with pytest.raises(RowsTooMany):
        await ask(graph, u, {})
    stopped = sum(c[0] == "check_access_rows" for c in graph.calls)
    graph.calls.clear()
    graph.record_rows_max = 10_000
    assert (await ask(graph, u, {}))["total"] == 200
    full = sum(c[0] == "check_access_rows" for c in graph.calls)
    # the 400 hidden records sort first, so their checks are paid before (a declared timing residual); the readable ones stop after 3 batches of 10
    assert stopped == full - (200 // 10 - 3), (stopped, full)


async def test_a_reach_the_store_calls_incomplete_is_unavailable_never_a_partial_answer() -> None:
    """The reach is read uncut, so a store that still answers "incomplete" is an unknown state: unavailable, never the
    documents it did name."""
    graph, u = _many_groups_world(5, 0)

    async def incomplete(*_: Any, **__: Any) -> tuple[list[str], bool]:  # noqa: ANN401
        return [], False

    graph.record_filter_readable = incomplete  # type: ignore[method-assign]
    with pytest.raises(RowsUnavailable):
        await ask(graph, u, {})


def _copy_pair_world(box_readable: bool) -> tuple[RowsGraph, str]:
    """One document in two connectors: the Box copy has the smaller id."""
    b = WorldBuilder()
    box, sp = b.node(Node("box", "app")), b.node(Node("sp", "app"))
    u = b.principal("u")
    for app in (box, sp):
        b.gate(u, app)
    b.node(Node("a-copy", "record", box, "OPEN" if box_readable else "RESTRICTED", parents=(Parent(box),), vrid="doc"))
    b.node(Node("b-copy", "record", sp, "OPEN", parents=(Parent(sp),), vrid="doc"))
    if box_readable:
        b.grant(u, "a-copy")
    b.grant(u, "b-copy")
    graph = RowsGraph(b.build())
    graph.records[graph.ns.id("a-copy")]["sourceLastModifiedTimestamp"] = 1_000
    graph.records[graph.ns.id("b-copy")]["sourceLastModifiedTimestamp"] = 2_000_000
    return graph, u


async def test_a_copy_pair_across_connectors_is_read_in_the_asked_connector() -> None:
    graph, u = _copy_pair_world(box_readable=True)
    sp, box = graph.ns.id("sp"), graph.ns.id("box")
    scoped = await ask(graph, u, {"filters": {"apps": [sp], "updatedAfterMs": 1_000_000}, "columns": ["connector", "updatedAt"]})
    assert scoped["total"] == 1
    assert scoped["rows"] == [{"recordId": graph.ns.id("b-copy"), "connector": {"id": sp, "name": "sp"}, "updatedAt": 2_000_000}]
    # unscoped, the smallest readable copy is cited and the date filter reads that copy (declared: filters apply to the cited copy)
    unscoped = await ask(graph, u, {"columns": ["connector"]})
    assert unscoped["total"] == 1 and unscoped["rows"][0]["connector"]["id"] == box
    assert (await ask(graph, u, {"filters": {"updatedAfterMs": 1_000_000}}))["total"] == 0
    assert (await ask(graph, u, {"filters": {"apps": [box]}}))["total"] == 1


async def test_every_copy_is_checked_and_the_readable_one_is_cited() -> None:
    graph, u = _copy_pair_world(box_readable=False)
    answer = await ask(graph, u, {"columns": ["connector"]})
    assert answer["total"] == 1 and answer["rows"][0]["recordId"] == graph.ns.id("b-copy")
    asked = [c[1] for c in graph.calls if c[0] == "check_access_rows"]
    assert [a["nodes"] for a in asked] == [2], "both copies in one node check; nothing left for the fallback"
    assert (await ask(graph, u, {"filters": {"apps": [graph.ns.id("box")]}}))["total"] == 0


async def test_a_document_whose_read_copies_all_fail_falls_back_to_a_readable_one() -> None:
    graph, u = _copy_pair_world(box_readable=False)
    unlisted = graph.ns.id("b-copy")
    copies = graph.get_vrid_copies

    async def without(*a: Any, **kw: Any) -> list[tuple[str, str, str, str]]:  # noqa: ANN401
        return [row for row in await copies(*a, **kw) if row[0] != unlisted]

    graph.get_vrid_copies = without  # type: ignore[method-assign]
    answer = await ask(graph, u, {"columns": ["connector"]})
    assert answer["total"] == 1 and answer["rows"][0]["recordId"] == unlisted
    asked = [c[1] for c in graph.calls if c[0] == "check_access_rows"]
    assert asked[0]["nodes"] == 1 and asked[1]["vrids"] == 1, "node check first, then the fallback by document"


def _shape(copies: list[tuple[str, str, str]], *, apps: tuple[str, ...] = ("A", "B")) -> tuple[RowsGraph, str]:
    """One document ("doc") with the given copies: (record id, app, "readable" | "hidden" | "unindexed"), each directly under
    its app; the viewer is gated into every app. Record ids decide which copy a listing names first (the smallest)."""
    b = WorldBuilder()
    for a in apps:
        b.node(Node(a, "app"))
    u = b.principal("u")
    for a in apps:
        b.gate(u, a)
    for rid, app, kind in copies:
        b.node(Node(rid, "record", app, "RESTRICTED" if kind == "hidden" else "OPEN", parents=(Parent(app),), vrid="doc",
                    indexing="QUEUED" if kind == "unindexed" else "COMPLETED"))
        if kind != "hidden":
            b.grant(u, rid)
    return RowsGraph(b.build()), u


async def test_one_node_check_never_carries_more_than_a_batch_of_ids_and_copies_are_read_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A document with many copies: every copy is checked, but no ``check_access`` call carries more than ``CHECK_BATCH``
    node ids and no copies read returns more than ``CHECK_BATCH`` rows, so neither grows with the copy count."""
    assert engine.CHECK_BATCH == 5_000
    monkeypatch.setattr(engine, "CHECK_BATCH", 10)
    graph, u = _shape([(f"c{i:02d}", "AB"[i % 2], "readable" if i == 24 else "hidden") for i in range(25)]
                      + [(f"z{i:02d}", "A", "readable") for i in range(3)])
    graph.records[graph.ns.id("z00")]["virtualRecordId"] = "other"
    answer = await ask(graph, u, {"columns": ["connector"]})
    assert answer["total"] == 2 and {r["recordId"] for r in answer["rows"]} == {graph.ns.id("c24"), graph.ns.id("z00")}
    nodes = [c[1]["nodes"] for c in graph.calls if c[0] == "check_access_rows" and c[1]["nodes"]]
    assert max(nodes) <= 10 and sum(nodes) >= 25, nodes
    pages = [c[1] for c in graph.calls if c[0] == "get_vrid_copies"]
    assert {p["limit"] for p in pages} == {11} and len(pages) == 3, pages  # 28 copies: 10, 10, 8 (a row past each page)


async def test_copies_that_fill_a_page_exactly_take_one_read_per_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """20 copies at a page of 10: two copies reads, never a third that only finds nothing (each read asks for a row past the page)."""
    monkeypatch.setattr(engine, "CHECK_BATCH", 10)
    graph, u = _shape([(f"c{i:02d}", "AB"[i % 2], "readable" if i == 19 else "hidden") for i in range(20)])
    answer = await ask(graph, u, {"columns": ["connector"]})
    assert answer["total"] == 1 and answer["rows"][0]["recordId"] == graph.ns.id("c19")
    assert [c[1]["limit"] for c in graph.calls if c[0] == "get_vrid_copies"] == [11, 11]


async def test_a_scoped_fallback_cites_a_readable_copy_in_the_asked_connector() -> None:
    """The listed copy in A is hidden; A has a readable copy, and B a smaller one. Asked for A, the row is A's readable copy:
    the fallback is limited to the asked connectors (else it would cite B's and the document would be lost)."""
    graph, u = _shape([("a1", "A", "hidden"), ("a2", "A", "readable"), ("0b", "B", "readable")])
    answer = await ask(graph, u, {"filters": {"apps": [graph.ns.id("A")]}, "columns": ["connector"]})
    assert answer["total"] == 1 and [r["recordId"] for r in answer["rows"]] == [graph.ns.id("a2")]


async def test_a_listed_copy_outside_the_asked_connectors_is_never_a_row() -> None:
    """A listing that names a readable copy outside the asked connectors (here B's, the smallest) does not make it the row:
    the scope is checked again on what is read, and A's readable copy is cited instead."""
    graph, u = _shape([("a1", "A", "hidden"), ("a2", "A", "readable"), ("0b", "B", "readable")])
    graph.listing_scoped = False
    answer = await ask(graph, u, {"filters": {"apps": [graph.ns.id("A")]}, "columns": ["connector"]})
    assert [r["connector"]["id"] for r in answer["rows"]] == [graph.ns.id("A")]
    assert answer["total"] == 1 and answer["rows"][0]["recordId"] == graph.ns.id("a2")


async def test_a_fallback_citation_in_a_switched_off_demo_connector_is_never_a_row() -> None:
    graph, u = _shape([("a1", "A", "hidden"), ("0d", "DEMO", "readable")], apps=("A", "DEMO"))
    answer = await ask(graph, u, {"columns": ["connector"]}, excluded_app_ids=frozenset({graph.ns.id("DEMO")}))
    assert answer["rows"] == [] and answer["total"] == 0
    assert (await ask(graph, u, {}))["total"] == 1, "the same document counts when the demo is on"


async def test_the_fallback_cites_an_indexed_copy_past_a_smaller_one_still_indexing() -> None:
    graph, u = _shape([("a1", "A", "hidden"), ("a2", "A", "unindexed"), ("a3", "A", "readable")])
    answer = await ask(graph, u, {})
    assert answer["total"] == 1 and [r["recordId"] for r in answer["rows"]] == [graph.ns.id("a3")]


async def test_a_listed_stub_the_node_check_admits_is_never_a_row() -> None:
    """A store admits a placeholder asked by node id (so a browse can open it); the node check names it as one and the
    rows leave it out."""
    b = WorldBuilder()
    b.node(Node("A", "app"))
    u = b.principal("u")
    b.gate(u, "A")
    b.node(Node("stub", "record", "A", "OPEN", parents=(Parent("A"),), placeholder=True))
    b.node(Node("real", "record", "A", "OPEN", parents=(Parent("A"),)))
    b.grant(u, "real")
    graph = RowsGraph(b.build())
    answer = await ask(graph, u, {})
    assert [r["recordId"] for r in answer["rows"]] == [graph.ns.id("real")] and answer["total"] == 1


def _declared_world() -> tuple[RowsGraph, str]:
    """u passes the gate of a record-level app. ``dec`` declares its own scope and is granted to u, ``sub`` hangs below it; ``reach`` declares
    its scope, is granted to nobody, and the walk from the app reaches it. One RESTRICTED record belongs to each, with no inheritance edge:
    check_access admits them by its declared arm alone. ``out`` belongs to an ordinary group u is not granted."""
    b = WorldBuilder()
    app = b.node(Node("A", "app"))
    u = b.principal("u")
    b.gate(u, app)
    dec = b.node(Node("dec", "group", app, "RESTRICTED", parents=(Parent(app),), belongs=(app,), model="RECORD_GROUP_LEVEL"))
    sub = b.node(Node("sub", "group", app, "RESTRICTED", parents=(Parent(dec),)))
    reach = b.node(Node("reach", "group", app, "OPEN", parents=(Parent(app),), belongs=(app,), inherits=(app,), model="RECORD_GROUP_LEVEL"))
    plain = b.node(Node("plain", "group", app, "RESTRICTED", parents=(Parent(app),), belongs=(app,)))
    b.grant(u, dec)
    for rid, group in (("r-in", dec), ("r-under", sub), ("r-reach", reach), ("out", plain)):
        b.node(Node(rid, "record", app, "RESTRICTED", parents=(Parent(group),), belongs=(group,)))
    return RowsGraph(b.build()), u


async def test_a_record_only_the_declared_arm_admits_is_a_row() -> None:
    graph, u = _declared_world()
    answer = await ask(graph, u, {"columns": ["recordName"], "sort": {"column": "recordName", "order": "asc"}})
    assert [r["recordId"] for r in answer["rows"]] == [graph.ns.id(r) for r in ("r-in", "r-reach", "r-under")]
    listed = await graph.get_accessible_virtual_record_ids(graph.ns.id(u), graph.ns.org)
    assert {graph.ns.id(r) for r in ("r-in", "r-reach", "r-under")} <= set(listed.values()), "the listing names what the declared arm admits"
