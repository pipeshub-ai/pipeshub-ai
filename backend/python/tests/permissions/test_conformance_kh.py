"""The Knowledge Hub layer against the oracle, on Neo4j and ArangoDB.

Every golden world and the generated worlds: no row the oracle denies, a total that is the row count, counts by
type that sum the rows, and facet totals that count only what the viewer may read. Needs the throwaway stores of
`tests/integration/graph_permissions/docker-compose.yml`.
"""

from __future__ import annotations

import logging
import warnings
from collections import Counter
from functools import partial
from typing import TYPE_CHECKING

import pytest

from app.services.graph_db.arango.arango_http_provider import ArangoHTTPProvider
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider
from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

from . import gen
from .closed_door_listing import DoorFindings, closed_door_findings
from .kh_layer import (
    PARTS,
    KhFinding,
    _Config,
    browse_pages,
    check_world,
    check_worlds,
    children_of,
    counts_from_the_second_page,
    cursor_in_the_clear,
    on_every_store,
    refused_by_cap,
    world_part,
)
from .kh_stub_worlds import WORLDS as STUB_WORLDS
from .kh_stub_worlds import many_stubs, stub_undecided_world
from .kh_worlds import (
    APPSIDE,
    ARROW,
    CAPSTUB,
    CROSSREACH,
    DECLDEEP,
    DECLHIDE,
    DECLMEMBERSTUB,
    DECLPAG,
    DECLSTUB,
    DEEP_CHAIN,
    DEEPOPEN,
    DEEPSEED,
    DEPTHDEL,
    DOOR_WORLDS,
    FLATSIDE,
    FOLDERSTUB,
    FROMAPPSEED2,
    FROMAPPSEED2B,
    GROUPBELONGS,
    HIDESEED,
    INHERITKID,
    INHERITSEED,
    KEYCLASH,
    KH_WORLDS,
    LEVELS,
    NESTSTUB,
    OPENGRANT,
    OPENGRANTTEAM,
    OPENGROUP,
    OPENSTUB,
    PAGMEMBER,
    PAGSEED,
    PAGSTORY,
    REACHSTUB,
    SCOPEDSIDE,
    SCOPEDTWO,
    SEEDREACH,
    SIDEKID,
    SIDESEED,
    STUBQ,
    STUBSEED,
    STUBTOP,
    TWODECL,
    TWOWAY,
    UNPLACED,
    WIDE,
    XBADGE,
    XDECL,
    XGRANT,
    XHOP,
    XLINK,
    XLINKBADGE,
    XSTUB,
)
from .layers import world_org
from .runner import OracleLayer
from .scenario import Scenario, load_all

if TYPE_CHECKING:
    from .layers import GraphCheckLayer

pytestmark = [pytest.mark.integration, pytest.mark.timeout(0)]  # sized by the scenario set and PERM_GEN_WORLDS

# The listing's queries make Neo4j warn about every property a sparse world lacks; pytest keeps each record of a test, and the generated worlds
# run out of memory on them.
logging.getLogger("neo4j.notifications").setLevel(logging.ERROR)
# `gap` is reported, never failed: the shapes the oracle cannot decide (an upload, which has its own surface, and a node under a group that hides its
# children), a row a browse lists that the oracle refuses only for its hop cap (`refused_by_cap`), and a stub left out whose listing lies past the
# children its listing asks the check about. A readable node the flatten listing or a browse leaves out is `under` or `browse_gap` and fails, however
# deep it lies and however many children sort ahead of it. `truncated` counts the rows a viewer's whole-tree browse did not open
# past `MAX_OPENS`; `unlisted`, a node the viewer may open that no browse of the whole tree lists (the shapes `kh_layer._browse` names).
GAPS = {"gap", "truncated", "unlisted"}


def _describe(found: list[KhFinding]) -> str:
    return "\n".join(f"{f.kind} {f.scenario} {f.viewer}: {f.detail}" for f in found[:40])


def _bad(found: list[KhFinding], known: set[tuple[str, str]] = frozenset()) -> list[KhFinding]:
    return [f for f in found if f.kind not in GAPS and (f.kind != "browse_gap" or (f.scenario, f.detail) not in known)]


def _report(where: str, found: list[KhFinding]) -> None:
    """The findings reported, not failed, counted by class in one warning: pytest lists it in the run's summary."""
    counts = Counter(f.kind for f in found if f.kind in GAPS)
    if counts:
        warnings.warn(f"{where}: reported {dict(sorted(counts.items()))}", stacklevel=2)


def _assert_each_store(results: list[tuple[GraphCheckLayer, list[KhFinding] | Exception]], report: str, fail: str) -> None:
    """Each store's findings reported and asserted on their own, ``report`` and ``fail`` naming it (``{store}``). A store that raised fails as
    itself, and does not hide what the other found: one failure is raised as it is, two as a group."""
    problems: list[Exception] = []
    for layer, found in results:
        if isinstance(found, Exception):
            found.add_note(f"raised on {layer.name}")
            problems.append(found)
            continue
        _report(report.format(store=layer.name), found)
        bad = _bad(found)
        if bad:
            problems.append(AssertionError(f"{fail.format(store=layer.name)}\n{_describe(bad)}"))
    if len(problems) > 1:
        raise ExceptionGroup(f"{len(problems)} stores failed", problems)
    if problems:
        raise problems[0]


def _legacy(layer: object) -> bool:
    """Whether ``layer`` browses with Neo4j's opt-out legacy browse (``KH_BROWSE_MODE=legacy``)."""
    return getattr(layer, "name", "") == "neo4j" and Neo4jProvider.kh_browse_mode() == "legacy"


def _split(layer: object) -> bool:
    """Whether ``layer`` browses with the split browse (docs/knowledge-hub-browse.md), which has no sample and no time budget."""
    return getattr(layer, "name", "") == "neo4j" and Neo4jProvider.kh_browse_mode() == "split"


async def test_golden_worlds_count_what_the_viewer_may_read(graph_layers) -> None:
    scenarios: list[Scenario] = load_all()
    worlds = [*dict.fromkeys(s.final_world() for s in scenarios), *KH_WORLDS]      # shapes no generator builds: the connector check of every arm, arrows, a multi-page walk
    results = await on_every_store(graph_layers, partial(check_worlds, worlds=worlds, tag="golden"))
    _assert_each_store(results, "{store} golden", "{store}")


async def test_a_closed_door_of_a_custom_source_names_nothing_to_search_flatten_or_page_token(graph_layers) -> None:
    """Two people with the same grants in a custom source, one with a closed door: the closed one finds nothing of it by name, by a flatten from
    one of its nodes or with the other's page tokens, and everything they may read elsewhere; nor does the other once their door closes."""
    async def run(layer) -> list[DoorFindings]:
        found = []
        for world in DOOR_WORLDS:
            try:
                await layer.preload([world])
                found.append(await closed_door_findings(layer, world))
            finally:
                await layer.release([world])
        return found

    for layer, found in await on_every_store(graph_layers, run):
        if isinstance(found, Exception):
            raise found
        assert not (wrong := [w for f in found for w in f.wrong]), f"{layer.name}\n" + "\n".join(wrong[:40])
        assert all(sum(getattr(f, k) for f in found) > 10 for k in ("searched", "flattened", "tokens")), f"{layer.name}: {found}"


@pytest.mark.parametrize("withdrawn", [False, True], ids=["listed", "withdrawn"])
async def test_linked_source_accounts_count_what_the_viewer_may_read(account_layers, withdrawn_layers, withdrawn: bool) -> None:
    """The worlds that link a user to a source account, the account stored as a SourceAccount node (listed, or withdrawn: it gives nothing):
    every row, total, count, facet and arrow is still the oracle's on each store."""
    worlds = [*dict.fromkeys(w for w in (*(s.final_world() for s in load_all()), *KH_WORLDS) if w.links), *(w for _, w in gen.linked_cover())]
    assert worlds
    results = await on_every_store(withdrawn_layers if withdrawn else account_layers, partial(check_worlds, worlds=worlds, tag="linked"))
    _assert_each_store(results, "{store} linked", "{store}")


async def test_a_stub_on_the_way_to_a_node_the_open_app_reads_is_listed_and_opens(graph_layers) -> None:
    """The conformance check leaves stubs out of the children it expects, so this one asks the browse directly: in an App that opens everything the
    folder lists the stub, with an arrow, and opening the stub lists what it leads to."""
    for layer in graph_layers:
        await layer.preload([OPENSTUB])
        assert await children_of(layer, OPENSTUB, "u", "g", "recordGroup") == {"p": True}, layer.name
        assert await children_of(layer, OPENSTUB, "u", "p", "record") == {"s": True}, layer.name
        await layer.release([OPENSTUB])


async def test_a_stub_is_listed_only_where_a_browse_of_the_stub_itself_lists_something(graph_layers) -> None:
    """A stub's way below it is read as a browse of the stub starts, not as the folder it is listed under: in a declared group that walk starts
    below a seed, so a stub that leads only to a strict node is not listed, and the group shows no arrow."""
    for layer in graph_layers:
        await layer.preload([DECLSTUB])
        try:
            assert await children_of(layer, DECLSTUB, "u", "s", "record") == {}, layer.name
            assert await children_of(layer, DECLSTUB, "u", "d", "recordGroup") == {}, layer.name
            assert await children_of(layer, DECLSTUB, "u", "g", "recordGroup") == {"d": False}, layer.name
            bad = _bad(await check_world(layer, DECLSTUB, "declstub"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([DECLSTUB])


async def test_a_stub_is_listed_where_a_browse_of_the_stub_itself_lists_something(graph_layers) -> None:
    """A stub's reach is every route a browse of it starts from, not the hop from the folder it is listed under: below a folder that does not pass it
    on, a stub the App reaches through another folder is listed, with an arrow, as the way to the strict node a browse of it lists; so is its
    folder's arrow. Whether the folder's rule passes the stub (SCOPEDTWO, by the declared scope) or not (TWOWAY)."""
    for world in (TWOWAY, SCOPEDTWO):
        for layer in graph_layers:
            await layer.preload([world])
            try:
                assert await children_of(layer, world, "u", "s", "record") == {"t": False}, layer.name
                assert await children_of(layer, world, "u", "p", "recordGroup") == {"s": True}, layer.name
                assert (await children_of(layer, world, "u", "A", "app") or {}).get("p") is True, layer.name
                bad = _bad(await check_world(layer, world, "twoway"))
                assert not bad, f"{layer.name}\n{_describe(bad)}"
            finally:
                await layer.release([world])


async def test_a_folder_lists_each_stub_once_over_its_pages(graph_layers) -> None:
    """A stub the folder's rule lists and its reach reaches is one row: once over every page, and counted once in the total."""
    for layer in graph_layers:
        await layer.preload([FOLDERSTUB])
        try:
            items, totals, counted = await browse_pages(layer, FOLDERSTUB, "u", "f", "folder")
            ns = await layer._ns(FOLDERSTUB)
            ids = [ns.local(item.id) for item in items]
            assert sorted(ids) == sorted(["s", *(f"f{i}" for i in range(8))]), layer.name
            assert set(totals) == set(counted) == {9}, (layer.name, totals, counted)
            bad = _bad(await check_world(layer, FOLDERSTUB, "folderstub"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([FOLDERSTUB])


async def test_counts_asked_for_from_the_second_page_on_describe_the_whole_folder(graph_layers) -> None:
    """A first page asked without counts issues a cursor carrying the total alone; every later page that asks for counts gets counts by type that add
    up to its total, as the rows of the whole folder do (they came back empty beside a total until the carried total aged out)."""
    for layer in graph_layers:
        await layer.preload([FOLDERSTUB])
        try:
            items, pages = await counts_from_the_second_page(layer, FOLDERSTUB, "u", "f", "folder", 4)
            assert len(items) == 9 and len(pages) == 2, (layer.name, len(items), pages)
            by_type = dict(Counter(i.nodeType for i in items))
            assert all(p == (9, 9, 9, by_type) for p in pages), (layer.name, pages, by_type)
        finally:
            await layer.release([FOLDERSTUB])


async def test_a_node_the_oracle_admits_past_the_cap_is_listed_under_its_parent(graph_layers) -> None:
    """A seed, and a member of an App that opens everything, are admitted with no hop cap: below depth 50 each link is listed under its parent,
    with an arrow, and the layer never excuses one as the cap's (`refused_by_cap` reads the verdict, not the depth)."""
    for world in (DEEPSEED, DEEPOPEN):
        assert not any(refused_by_cap(OracleLayer(graph_layers[0].shape), world, "u", f"c{i}") for i in range(DEEP_CHAIN))
        for layer in graph_layers:
            await layer.preload([world])
            try:
                for i in range(46, DEEP_CHAIN - 1):
                    assert await children_of(layer, world, "u", f"c{i}", "record") == {f"c{i + 1}": i + 2 < DEEP_CHAIN}, (layer.name, i)
            finally:
                await layer.release([world])


async def test_a_browse_lists_every_child_the_check_admits_however_many_sort_ahead_of_it(graph_layers) -> None:
    """WIDE: f's 230 children are all left to the check, which admits the first ten and the last thirty (past the first 200 by id). Every page
    of f lists them in order, the later pages from the cursor of the earlier, with a total that is exact or says it is a lower bound. g's
    second page starts at a child the check admitted on the first."""
    readable = [f"k{i:03d}" for i in (*range(10), *range(200, 230))]
    for layer in graph_layers:
        await layer.preload([WIDE])
        try:
            assert list(await children_of(layer, WIDE, "u", "f", "recordGroup")) == readable[:7], layer.name
            items, totals, counted = await browse_pages(layer, WIDE, "u", "f", "recordGroup")
            ns = await layer._ns(WIDE)
            assert [ns.local(i.id) for i in items] == readable, layer.name
            assert set(totals) == set(counted) == {len(readable)}, (layer.name, totals, counted)
            items, totals, _ = await browse_pages(layer, WIDE, "u", "g", "recordGroup")
            assert [ns.local(i.id) for i in items] == [f"j{i:02d}" for i in range(10)] and set(totals) == {10}, layer.name
            bad = _bad(await check_world(layer, WIDE, "wide"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([WIDE])


async def test_a_page_that_ends_where_the_check_was_last_asked_names_no_child_the_viewer_may_not_open(graph_layers, monkeypatch) -> None:
    """WIDE with no time to ask past the first window: the first page of f ends at the last child asked, k199, which the viewer may not open, and
    the next page resumes there. The cursor carries that position sealed: a client reading it finds no name or id of a child it may not open,
    and the pages still list all forty readable children in order."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_UNDECIDED_BUDGET_S", -1.0)
    readable = [f"k{i:03d}" for i in (*range(10), *range(200, 230))]
    denied = [f"k{i:03d}" for i in range(10, 200)]
    for layer in graph_layers:
        await layer.preload([WIDE])
        try:
            ns, cursors = await layer._ns(WIDE), []
            items, _, _ = await browse_pages(layer, WIDE, "u", "f", "recordGroup", 50, cursors=cursors)
            assert [ns.local(i.id) for i in items] == readable, layer.name
            # The split browse decides every child before the page, so the forty fit one page and no cursor resumes a check.
            assert cursors or _split(layer), layer.name
            assert not [n for c in cursors for n in denied if n in cursor_in_the_clear(c)], layer.name
        finally:
            await layer.release([WIDE])


@pytest.fixture(params=["every_child", "children_order"])
async def wide_starts(request: pytest.FixtureRequest, graph_layers, monkeypatch: pytest.MonkeyPatch) -> None:
    """Neo4j's split browse reads every start with a child as one wider than it holds whole (`Neo4jProvider._KH_SPLIT_START_MAX`): its children
    with the page, in the page's order, sixteen a read, each read asked of the check. ``children_order``: the name order's windows read
    from the children order index, its stamps written after each load (the loader writes the graph directly, as an older install holds it,
    and the migration stamps it)."""
    monkeypatch.setenv("KH_BROWSE_MODE", "split")
    monkeypatch.setattr(Neo4jProvider, "_KH_SPLIT_START_MAX", 0)
    monkeypatch.setattr(Neo4jProvider, "_KH_UNDECIDED_WINDOW_MAX", 16)
    if request.param == "children_order":
        async def ready(_self: Neo4jProvider) -> bool:
            return True

        monkeypatch.setattr(Neo4jProvider, "_kh_children_order_ready", ready)
        for layer in (layer for layer in graph_layers if layer.name == "neo4j"):
            async def load_and_stamp(nodes: list, edges: list, _load=layer._load, _layer=layer) -> None:
                await _load(nodes, edges)
                await _layer._provider.stamp_kh_children_order()

            monkeypatch.setattr(layer, "_load", load_and_stamp)
            await layer._provider.stamp_kh_children_order()      # the worlds an earlier test left loaded


async def test_a_start_read_in_windows_lists_what_the_viewer_may_read(graph_layers, wide_starts) -> None:
    """Every golden world and shape with each start read in windows: the rows, totals, counts and arrows hold to the oracle as they do with the
    start held whole."""
    worlds = [*dict.fromkeys(s.final_world() for s in load_all()), *KH_WORLDS]
    layers = [layer for layer in graph_layers if layer.name == "neo4j"]
    results = await on_every_store(layers, partial(check_worlds, worlds=worlds, tag="wide-start"))
    _assert_each_store(results, "{store} golden, starts read in windows", "{store}, starts read in windows")


async def test_a_start_read_in_windows_ends_its_page_where_the_check_was_last_asked(graph_layers, wide_starts, monkeypatch) -> None:
    """WIDE with each start read in windows and no time to ask past the first: every page ends at the last child asked and the next resumes
    there, the pages list all forty readable children in order, and no cursor names a child the viewer may not open."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_UNDECIDED_BUDGET_S", -1.0)
    readable = [f"k{i:03d}" for i in (*range(10), *range(200, 230))]
    denied = [f"k{i:03d}" for i in range(10, 200)]
    for layer in (layer for layer in graph_layers if layer.name == "neo4j"):
        await layer.preload([WIDE])
        try:
            ns, cursors = await layer._ns(WIDE), []
            items, totals, counted = await browse_pages(layer, WIDE, "u", "f", "recordGroup", 50, cursors=cursors)
            assert [ns.local(i.id) for i in items] == readable
            # Each read ends at its window, so the pages resume (the service reads on from a short one).
            assert len(cursors) > 1 and set(totals) == set(counted) == {len(readable)}, (len(cursors), totals, counted)
            assert not [n for c in cursors for n in denied if n in cursor_in_the_clear(c)]
        finally:
            await layer.release([WIDE])


async def test_a_chain_top_whose_group_is_a_placeholder_is_reached_from_the_app(graph_layers) -> None:
    """STUBTOP: r is granted, belongs to the placeholder group s and hangs from nothing. Opening s lists r, so the folder f lists s with an arrow
    (Neo4j left s out and f showed no arrow, so no browse reached r). A store that keeps no placeholder group places r under the App instead. On
    every store a browse from the App reaches r, following the arrows."""
    for layer in graph_layers:
        await layer.preload([STUBTOP])
        try:
            reached, queue = {}, [("A", "app")]
            while queue:
                node, kind = queue.pop()
                for row, arrow in (await children_of(layer, STUBTOP, "u", node, kind) or {}).items():
                    reached[row] = arrow
                    if arrow:
                        queue.append((row, "recordGroup" if STUBTOP.node(row).kind == "group" else "record"))
            assert "r" in reached, (layer.name, reached)
            bad = _bad(await check_world(layer, STUBTOP, "stubtop"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([STUBTOP])


async def test_the_declared_group_arm_lists_only_its_own_connectors_records(graph_layers) -> None:
    """The worlds with a record of another connector inside a declared group (node `m4`): no row the oracle denies, no count that includes one."""
    worlds = [w for w in [*dict.fromkeys(s.final_world() for s in load_all()), *KH_WORLDS] if "m4" in {n.id for n in w.nodes}]
    assert worlds
    for layer in graph_layers:
        await layer.preload(worlds)
        bad: list[KhFinding] = []
        for i, world in enumerate(worlds):
            bad += _bad(await check_world(layer, world, f"declared-{i}"))
        await layer.release(worlds)
        assert not bad, f"{layer.name}\n{_describe(bad)}"


async def test_a_grant_to_another_connectors_principal_lists_opens_and_passes_the_record_check(graph_layers) -> None:
    """A record granted only to a role of another connector that the viewer holds: its folder lists it, opening it is admitted, and the record
    check admits it, on both stores; a sibling with no grant is none of these."""
    for layer in graph_layers:
        await layer.preload([XGRANT])
        try:
            ns = await layer._ns(XGRANT)
            assert await children_of(layer, XGRANT, "u", "f", "recordGroup") == {"m": False}, layer.name
            assert await children_of(layer, XGRANT, "u", "m", "record") == {}, layer.name
            assert await children_of(layer, XGRANT, "u", "n", "record") is None or not await children_of(layer, XGRANT, "u", "n", "record")
            with world_org(ns):
                assert await layer._provider.check_record_access_with_details(ns.id("u"), ns.org, ns.id("m")), layer.name
                assert await layer._provider.check_record_access_with_details(ns.id("u"), ns.org, ns.id("n")) is None, layer.name
            bad = _bad(await check_world(layer, XGRANT, "xgrant"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([XGRANT])


async def test_a_group_of_another_connector_under_a_declared_group_is_not_listed_there(graph_layers) -> None:
    """The check decides a group in its own App, so a group of App B filed under a declared group of App A is neither listed under it nor gives
    it an arrow: the declared group opens to nothing, and shows no arrow."""
    for layer in graph_layers:
        await layer.preload([XDECL])
        try:
            assert (await children_of(layer, XDECL, "u", "A", "app") or {}).get("d") is False, layer.name
            assert await children_of(layer, XDECL, "u", "d", "recordGroup") == {}, layer.name
            bad = _bad(await check_world(layer, XDECL, "xdecl"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([XDECL])


async def test_review_shapes_list_what_the_oracle_admits(graph_layers) -> None:
    """The listing arms, held to the oracle: an open App reads a record that belongs to it as a member, not a group (OPENGROUP); a declaration the
    walk from the App reaches below a group is a scope (DECLDEEP); a stub of another connector is not listed in this App, nor lights an arrow
    (XSTUB); and the sidebar keeps a record a seed lists when its own reach opens a child (CROSSREACH)."""
    for layer in graph_layers:
        worlds = [OPENGROUP, DECLDEEP, XSTUB, CROSSREACH]
        await layer.preload(worlds)
        try:
            assert await children_of(layer, OPENGROUP, "u", "k", "record") == {"go": False}, layer.name
            assert await children_of(layer, DECLDEEP, "u", "F", "recordGroup") == {"M": False}, layer.name
            assert await children_of(layer, XSTUB, "u", "A", "app") == {"g": True}, layer.name
            assert await children_of(layer, XSTUB, "u", "g", "recordGroup") == {"r": False}, layer.name
            assert await children_of(layer, CROSSREACH, "u", "s", "record", only_containers=True) == {"R": True}, layer.name
            bad = [f for i, world in enumerate(worlds) for f in _bad(await check_world(layer, world, f"review-{i}"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release(worlds)


async def test_a_child_the_check_admits_by_its_own_reach_keeps_its_row_and_its_stub(graph_layers) -> None:
    """A child the rule does not pass under its parent, which the walk from the App reaches by another parent, is listed when the parent is
    opened (the check admits it). So the sidebar keeps the parent row before the page's arrows are settled (SIDEKID, APPSIDE), and a stub whose
    only child it is is listed (STUBQ)."""
    for layer in graph_layers:
        worlds = [SIDEKID, APPSIDE, STUBQ]
        await layer.preload(worlds)
        try:
            assert await children_of(layer, SIDEKID, "u", "f", "recordGroup", only_containers=True) == {"R": True}, layer.name
            assert (await children_of(layer, APPSIDE, "u", "A", "app", only_containers=True) or {}).get("R") is True, layer.name
            assert await children_of(layer, STUBQ, "u", "h", "recordGroup") == {"S": True}, layer.name
            bad = [f for i, world in enumerate(worlds) for f in _bad(await check_world(layer, world, f"ownreach-{i}"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release(worlds)


async def test_a_child_the_check_admits_by_any_arm_keeps_its_row_and_its_stub(graph_layers) -> None:
    """Where a node's rules list nothing under it, opening it lists what the check admits of its frontier: the children its browse asks the check
    about, and those of the stubs it lists on the way down. The sidebar keeps a record whose child the check admits below a seed (SIDESEED), a
    stub is listed over such a child (STUBSEED) and over a stub that holds a child the check admits by another parent (NESTSTUB). A stub whose
    readable child lies past the children its listing asks the check about is not listed, though opening it lists that child (CAPSTUB). A stub
    child the walk from the App reaches by another parent counts with what lies below it (REACHSTUB)."""
    for layer in graph_layers:
        worlds = [SIDESEED, STUBSEED, NESTSTUB, CAPSTUB, REACHSTUB]
        await layer.preload(worlds)
        try:
            assert await children_of(layer, SIDESEED, "u", "f", "recordGroup", only_containers=True) == {"R": True}, layer.name
            assert await children_of(layer, STUBSEED, "u", "h", "recordGroup") == {"S": True}, layer.name
            assert await children_of(layer, NESTSTUB, "u", "h", "recordGroup") == {"S": True}, layer.name
            assert await children_of(layer, NESTSTUB, "u", "S", "record") == {"T": True}, layer.name
            # Past the sample the legacy listing leaves the stub out; the split browse has no sample and lists it, since opening it lists k200.
            assert await children_of(layer, CAPSTUB, "u", "h", "recordGroup") == ({"S": True} if _split(layer) else {}), layer.name
            assert await children_of(layer, CAPSTUB, "u", "S", "record") == {"k200": False}, layer.name
            assert await children_of(layer, REACHSTUB, "u", "R", "record") == {"S": True}, layer.name
            assert await children_of(layer, REACHSTUB, "u", "f", "recordGroup") == {"R": True}, layer.name
            assert await children_of(layer, REACHSTUB, "u", "f", "recordGroup", only_containers=True) == {"R": True}, layer.name
            bad = [f for i, world in enumerate(worlds) for f in _bad(await check_world(layer, world, f"frontier-{i}"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release(worlds)


async def test_a_child_below_a_group_that_hides_its_children_is_listed_only_where_it_opens(graph_layers) -> None:
    """The check admits C below a seed, but C also hangs under a group that hides its children, and the walk from the App does not reach it: a
    browse of C refuses to open it, so the browse of its other parent R does not list it (nor take a place under the cap for it), R shows no
    arrow, and the seed does not list it either (HIDESEED). The same holds through the declared scope: a member of a declaration below the folder
    f, which the walk reaches, that a hiding group holds by another parent, is not listed under f (DECLHIDE)."""
    for layer in graph_layers:
        await layer.preload([HIDESEED, DECLHIDE])
        try:
            assert await layer.admitted(HIDESEED, "u", ["C"]) == {"C"}, layer.name
            assert await children_of(layer, HIDESEED, "u", "C", "record") is None, layer.name
            assert await children_of(layer, HIDESEED, "u", "f", "recordGroup") == {"R": False}, layer.name
            assert await children_of(layer, HIDESEED, "u", "R", "record") == {}, layer.name
            assert await children_of(layer, HIDESEED, "u", "s", "record") == {}, layer.name
            assert await layer.admitted(DECLHIDE, "u", ["c"]) == {"c"}, layer.name
            assert await children_of(layer, DECLHIDE, "u", "c", "record") is None, layer.name
            assert await children_of(layer, DECLHIDE, "u", "f", "recordGroup") == {}, layer.name
            bad = [f for w in (HIDESEED, DECLHIDE) for f in _bad(await check_world(layer, w, "hideseed"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([HIDESEED, DECLHIDE])


async def test_a_group_that_carries_access_only_is_no_row_and_each_record_under_it_is_listed_once(graph_layers) -> None:
    """A Jira security level's group (LEVELS): never listed, flattened or opened, no arrow for it, and every issue under it listed once, where it
    is filed; a record granted below it whose other parent the viewer cannot open is a chain-top of its own group, as if the level were not
    there. The access check still reads through it."""
    for layer in graph_layers:
        await layer.preload([LEVELS])
        try:
            assert await layer.admitted(LEVELS, "u", ["s1", "t1", "s2", "L"]) == {"s1", "t1", "s2", "L"}, layer.name
            assert await children_of(layer, LEVELS, "u", "P", "recordGroup") == {"E": True, "E2": True, "t1": True, "t2": False}, layer.name
            assert await children_of(layer, LEVELS, "u", "E", "record") == {"s1": False}, layer.name
            assert await children_of(layer, LEVELS, "y", "P", "recordGroup") == {"E": True, "E2": True, "o": False, "t1": False, "t2": False}, layer.name
            assert await children_of(layer, LEVELS, "w", "P", "recordGroup") == {"E": False, "t2": False}, layer.name
            assert "L" not in (await children_of(layer, LEVELS, "u", "J", "app", flattened=True) or {}), layer.name
            bad = _bad(await check_world(layer, LEVELS, "levels"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([LEVELS])


async def test_a_depth_bound_counts_hops_through_a_deleted_folder(graph_layers) -> None:
    """DEPTHDEL: the flatten of the App bounded to three hops lists r, which lies three hops down through the deleted folder x, and bounded to two it does not:
    the same on every store (ArangoDB's walk of the bound stopped at a deleted node, Neo4j's does not)."""
    from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
        KnowledgeHubService,
    )
    for layer in graph_layers:
        await layer.preload([DEPTHDEL])
        try:
            ns = await layer._ns(DEPTHDEL)
            service = KnowledgeHubService(logging.getLogger("kh-depth"), layer._provider, _Config())
            got = {}
            for depth in (2, 3):
                with world_org(ns):
                    page = await service.get_nodes(user_id=ns.id("u"), org_id=ns.org, parent_id=ns.id("A"), parent_type="app", limit=50,
                                                   sort_by="name", sort_order="asc", flattened=True, depth=depth)
                got[depth] = {ns.local(i.id) for i in page.items} if page.success else None
            assert got == {2: {"G"}, 3: {"G", "r"}}, (layer.name, got)
        finally:
            await layer.release([DEPTHDEL])


async def test_a_flattens_sidebar_keeps_a_record_exactly_where_its_arrow_is_on(graph_layers) -> None:
    """The sidebar of a flatten keeps the rows the flatten shows with children, by the flatten's own arrow: from the App, the stricter rule
    (FLATSIDE: f has no arrow, so the sidebar holds D alone); below a folder, read from the folder's reach (SCOPEDSIDE: R has an arrow, so the
    sidebar keeps it)."""
    for layer in graph_layers:
        await layer.preload([FLATSIDE, SCOPEDSIDE])
        try:
            flat = await children_of(layer, SCOPEDSIDE, "u", "G", "recordGroup", flattened=True)
            assert flat == {"R": True, "c": False}, layer.name
            assert await children_of(layer, SCOPEDSIDE, "u", "G", "recordGroup", flattened=True, only_containers=True) == {"R": True}, layer.name
            bad = [f for i, world in enumerate([FLATSIDE, SCOPEDSIDE]) for f in _bad(await check_world(layer, world, f"flatside-{i}"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([FLATSIDE, SCOPEDSIDE])


async def test_an_open_apps_member_is_matched_by_the_apps_handle_not_its_key(graph_layers) -> None:
    """ArangoDB keys are unique only within a collection: a record filed in a record group whose key is the App's key belongs to that group, not
    to the App, so an App that opens everything does not read it as a member. The browse of the seed lists nothing, as the oracle says."""
    layer = next((layer for layer in graph_layers if layer.name == "arango"), None)
    if layer is None:
        pytest.skip("ArangoDB only")
    await layer.preload([KEYCLASH])
    try:
        ns = await layer._ns(KEYCLASH)
        group = next(n for n in layer._compiled(KEYCLASH)["nodes"] if n["id"] == ns.id("d"))
        props = {k: v for k, v in group["props"].items() if k not in ("id", "permissionModel")}
        await layer._provider.http_client.execute_aql(
            "INSERT MERGE(@props, {_key: @key}) INTO recordGroups INSERT {_from: @record, _to: CONCAT('recordGroups/', @key)} INTO belongsTo",
            bind_vars={"props": props, "key": ns.id("A"), "record": f"records/{ns.id('m')}"})
        assert await children_of(layer, KEYCLASH, "u", "k", "record") == {}, layer.name
    finally:
        await layer.release([KEYCLASH])


async def test_an_open_app_reads_only_its_records_as_members_and_lists_only_its_own_stubs(graph_layers) -> None:
    """An App that opens everything reads a record that belongs to it as a member wherever it hangs, but not a group: below a seed the walk does
    not reach, a strict group of the App is not listed and an OPEN one that inherits from the seed is (OPENGROUP). A stub of another connector
    that hangs in this App's hierarchy is not listed here, nor lights the arrow of the row above it (XSTUB)."""
    for layer in graph_layers:
        await layer.preload([OPENGROUP, XSTUB])
        try:
            assert await children_of(layer, OPENGROUP, "u", "k", "record") == {"go": False}, layer.name
            assert await children_of(layer, XSTUB, "u", "A", "app") == {"g": True}, layer.name
            assert await children_of(layer, XSTUB, "u", "g", "recordGroup") == {"r": False}, layer.name
            assert await children_of(layer, XSTUB, "u", "r", "record") == {}, layer.name
            bad = [f for world in (OPENGROUP, XSTUB) for f in _bad(await check_world(layer, world, "openapp"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([OPENGROUP, XSTUB])


async def test_a_grant_on_a_node_of_another_app_passes_the_hop(graph_layers) -> None:
    """A grant counts on a node of any gated App: the walk from App A passes through x, a RESTRICTED record of App B the viewer is granted in B,
    so c (a STRICT record of A that inherits from x only) is listed and counted in the flatten, and g (a group of A under x) opens and lists d
    (XHOP). A source account's grant counts inside its own connector only, on that hop as anywhere: e is read through y, a node of the account's
    connector, and c is not read through x, a node of another (XLINK)."""
    verdicts = OracleLayer().explain(XLINK, "u", ["e", "c"])
    assert (verdicts["e"].admitted, verdicts["c"].admitted) == (True, False)
    for layer in graph_layers:
        await layer.preload([XHOP, XLINK])
        try:
            assert await children_of(layer, XHOP, "u", "g", "recordGroup") == {"d": False}, layer.name
            assert await layer.admitted(XLINK, "u", ["e", "c"]) == {"e"}, layer.name
            bad = [f for world in (XHOP, XLINK) for f in _bad(await check_world(layer, world, "xhop"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([XHOP, XLINK])


async def test_a_role_grants_on_any_gated_app_and_a_source_accounts_role_only_inside_its_connector(graph_layers) -> None:
    """A grant to a principal the viewer holds counts on a node of any gated App, whatever the principal's own connector (XBADGE: a role of App
    R opens c through x of App B, and a of App A). A source account's roles count inside the account's connector only, whatever their own
    (XLINKBADGE: e opens through y of B, z of A does not)."""
    oracle = OracleLayer()
    assert {k for k, v in oracle.explain(XBADGE, "u", ["c", "a"]).items() if v.admitted} == {"c", "a"}
    assert {k for k, v in oracle.explain(XLINKBADGE, "u", ["e", "z"]).items() if v.admitted} == {"e"}
    for layer in graph_layers:
        await layer.preload([XBADGE, XLINKBADGE])
        try:
            assert await layer.admitted(XBADGE, "u", ["c", "a"]) == {"c", "a"}, layer.name
            assert await layer.admitted(XLINKBADGE, "u", ["e", "z"]) == {"e"}, layer.name
            if layer.name == "neo4j":       # the other connectors' grants a page of A reads in one list (`_kh_v3_cross`)
                for world, want in ((XBADGE, {"x"}), (XLINKBADGE, {"y"})):
                    ns = await layer._ns(world)
                    with world_org(ns):
                        gate = await layer._provider.get_knowledge_hub_access_context_v2(ns.id("u"), ns.org)
                        cross = await layer._provider._kh_v3_cross(ns.id("u"), ns.org, gate["gated_app_ids"], ns.id("A"), None)
                    assert {ns.local(i) for i in cross or []} == want, (layer.name, cross)
            bad = [f for world in (XBADGE, XLINKBADGE) for f in _bad(await check_world(layer, world, "xbadge"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([XBADGE, XLINKBADGE])


async def test_a_viewer_past_the_bound_of_one_list_still_reads_through_every_cross_app_grant(graph_layers, monkeypatch) -> None:
    """Past the bound of one list of cross-connector grants, Neo4j tests them on each node instead: a node granted only through an id past the
    bound still opens what hangs below it, and a source account's grant still counts inside its own connector only. Here the bound is 0, so
    every id is past it."""
    from app.services.graph_db.neo4j.neo4j_provider import Neo4jProvider

    monkeypatch.setattr(Neo4jProvider, "_KH_CROSS_MAX", 0)
    worlds = (XHOP, XLINK, XBADGE, XLINKBADGE)
    for layer in (layer for layer in graph_layers if layer.name == "neo4j"):
        await layer.preload(worlds)
        try:
            assert await children_of(layer, XHOP, "u", "g", "recordGroup") == {"d": False}, layer.name
            bad = [f for world in worlds for f in _bad(await check_world(layer, world, "pastbound"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release(worlds)


async def test_a_granted_strict_group_below_a_seed_the_app_does_not_reach_is_read_and_listed_nowhere(graph_layers) -> None:
    """OPENGROUP with the strict group granted to the viewer, directly (OPENGRANT) or through a group of users (OPENGRANTTEAM). The oracle denies it: its
    only chain to the App runs through a declaration (R7 skips it), and a strict node is no seed. The access check of each store says the same, and the
    browse of the seed lists exactly what the check admits."""
    oracle = OracleLayer()
    for world in (OPENGRANT, OPENGRANTTEAM):
        v = oracle.explain(world, "u", ["gs"])["gs"]
        assert (v.admitted, v.reason) == (False, "R7:rgl-parent-skipped@d")
    for layer in graph_layers:
        await layer.preload([OPENGRANT, OPENGRANTTEAM])
        try:
            for world in (OPENGRANT, OPENGRANTTEAM):
                assert await layer.admitted(world, "u", ["k", "gs", "go"]) == {"k", "go"}, layer.name
                assert await children_of(layer, world, "u", "k", "record") == {"go": False}, layer.name
                bad = _bad(await check_world(layer, world, "opengrant"))
                assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([OPENGRANT, OPENGRANTTEAM])


@pytest.mark.parametrize(("kind", "part"), [(kind, part) for kind in sorted(gen.GENERATORS) for part in range(PARTS)],
                         ids=[f"{kind}-{part + 1}of{PARTS}" for kind in sorted(gen.GENERATORS) for part in range(PARTS)])
async def test_generated_worlds_count_what_the_viewer_may_read(graph_layers, kind: str, part: int) -> None:
    for seed in gen.seeds():
        worlds = gen.generate(kind, seed, gen.world_count())
        mine = world_part(len(worlds), part)
        results = await on_every_store(
            graph_layers, partial(check_worlds, worlds=worlds[mine.start:mine.stop], tag=f"{kind}-{seed}", first=mine.start))
        where = f"{{store}} {kind} seed {seed} worlds {mine.start}-{mine.stop - 1}"
        _assert_each_store(results, where, where)


async def test_a_child_inheriting_from_a_node_read_as_an_open_apps_member_is_listed_only_where_it_opens(graph_layers) -> None:
    """INHERITKID: r1 is read as a member of the open App and lists what the check admits below it. r4 inherits from r1 but is no seed's child and
    is not reached from the App, so the oracle denies it: the browse of r1 lists nothing, and neither does any other listing."""
    v = OracleLayer().explain(INHERITKID, "u", ["r1", "r4"])
    assert (v["r1"].admitted, v["r4"].admitted) == (True, False)
    for layer in graph_layers:
        await layer.preload([INHERITKID])
        try:
            assert await layer.admitted(INHERITKID, "u", ["r1", "r4"]) == {"r1"}, layer.name
            assert await children_of(layer, INHERITKID, "u", "r1", "record") == {}, layer.name
            # the arrows and the sidebar read the same rule: r1 shows no expand arrow and its sidebar lists no container
            assert await children_of(layer, INHERITKID, "u", "r1", "record", only_containers=True) == {}, layer.name
            assert (await children_of(layer, INHERITKID, "u", "A", "app") or {}).get("r1") is not True, layer.name
            assert (await children_of(layer, INHERITKID, "u", "A", "app", flattened=True) or {}).get("r4") is None, layer.name
            bad = _bad(await check_world(layer, INHERITKID, "inheritkid"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([INHERITKID])


async def test_a_seed_another_arm_admits_and_one_past_the_hop_limit_list_no_child_the_check_denies(graph_layers) -> None:
    """INHERITSEED: the declared group s2, granted and OPEN, is admitted by its declaration, so it is no seed for r4 below r1. SEEDREACH: a seed 50 hops up
    reads n50, and n51 is out of the check's reach, so a browse of n50 lists nothing. The listing applies the check's rule in both."""
    oracle = OracleLayer()
    assert not oracle.explain(INHERITSEED, "u", ["r4"])["r4"].admitted
    seen = oracle.explain(SEEDREACH, "u", ["n50", "n51"])
    assert (seen["n50"].admitted, seen["n51"].admitted) == (True, False)
    for layer in graph_layers:
        await layer.preload([INHERITSEED, SEEDREACH])
        try:
            assert await children_of(layer, INHERITSEED, "u", "r1", "record") == {}, layer.name
            assert await children_of(layer, SEEDREACH, "u", "n50", "record") == {}, layer.name
            assert await children_of(layer, SEEDREACH, "u", "n49", "record") == {"n50": False}, layer.name
            for world, tag in ((INHERITSEED, "inheritseed"), (SEEDREACH, "seedreach")):
                bad = _bad(await check_world(layer, world, tag))
                assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([INHERITSEED, SEEDREACH])



@pytest.mark.parametrize("window", [None, 1, "undecided"], ids=["default-window", "one-stub-window", "undecided-window-1"])
async def test_a_stub_filed_elsewhere_under_a_declared_group_is_listed_where_opening_it_lists_a_member(graph_layers, monkeypatch, window) -> None:
    """DECLMEMBERSTUB: d is a declared group u is granted, below a seed the walk from the App does not reach; its child s is a stub filed in a
    group u cannot read, over r, a member of d. The check admits s as the start of a browse and opening it lists r, so d lists s with an arrow, on
    every store (ArangoDB left it out: its stub candidates were only the stubs a walk from the App reaches). ``one-stub-window``: ArangoDB reads
    and asks about those stubs a window at a time, so a window of one reads the page that is full and then the one after it."""
    if window == "undecided":
        # the window the browse reads its undecided children by, below the arrow sample: it cut a page whose handles carried no sort key
        monkeypatch.setattr(IGraphDBProvider, "_KH_UNDECIDED_WINDOW_MAX", 1)
    elif window is not None:
        monkeypatch.setattr(ArangoHTTPProvider, "_KH_OPEN_STUBS_WINDOW", window)

    async def run(layer: GraphCheckLayer) -> list[KhFinding]:
        await layer.preload([DECLMEMBERSTUB])
        try:
            if _legacy(layer):
                # The opt-out legacy browse reads a stub's way only from the walk from the App and the rule: a known divergence, pinned so that a
                # change to it is seen (docs/knowledge-hub-browse.md, "Known divergences").
                assert await children_of(layer, DECLMEMBERSTUB, "u", "d", "recordGroup") == {}
                return []
            assert await children_of(layer, DECLMEMBERSTUB, "u", "g", "recordGroup") == {"d": True}
            assert await children_of(layer, DECLMEMBERSTUB, "u", "d", "recordGroup") == {"s": True}
            assert await children_of(layer, DECLMEMBERSTUB, "u", "s", "record") == {"r": False}
            return await check_world(layer, DECLMEMBERSTUB, "declmemberstub")
        finally:
            await layer.release([DECLMEMBERSTUB])

    _assert_each_store(await on_every_store(graph_layers, run), "{store} declmemberstub", "{store}")


# The listing a viewer must get from the worlds of `kh_stub_worlds` where the answer is certain on every store but legacy (viewer, node, parent type).
STUB_EXPECT = {
    "hiddenkids": [("u", "d", "recordGroup", {})],
    "hidegroup": [("u", "d", "recordGroup", {})],
    "delstub": [("u", "d", "recordGroup", {})],
    "refusedstub": [("u", "s", "record", None)],
    "stubchain": [("u", "d", "recordGroup", {"s1": True}), ("u", "s1", "record", {"s2": True}), ("u", "s2", "record", {"r": False})],
}
# What legacy may not do, whatever it leaves out: list a row the oracle refuses.
OVER = {"over", "browse_extra"}


@pytest.mark.parametrize("window", [None, 1, 3], ids=["default-window", "window-1", "window-3"])
@pytest.mark.parametrize("name", sorted(STUB_WORLDS))
async def test_a_stub_only_the_check_opens_is_listed_exactly_where_opening_it_lists_something(graph_layers, monkeypatch, name, window) -> None:
    """ten worlds around the stubs a browse of a declared group opens only because the check admits them as a start: every real child hidden
    (no way in), navigation hiding the stub, a deleted stub, a stub also reached by a walk from the App (one row), a chain of stubs, a stub the check
    refuses as a start, second viewers with less access, a stub of another connector, and ten stubs over four members read ``window`` at a time. Each
    world is held to the oracle on every store (a row the oracle refuses or a stub with nothing readable below it fails); legacy is held to no
    over-admit alone."""
    if window is not None:
        monkeypatch.setattr(ArangoHTTPProvider, "_KH_OPEN_STUBS_WINDOW", window)
    world = STUB_WORLDS[name]

    async def run(layer: GraphCheckLayer) -> list[KhFinding]:
        await layer.preload([world])
        try:
            if _legacy(layer):
                return [f for f in await check_world(layer, world, f"stub-{name}") if f.kind in OVER]
            for viewer, node, parent_type, want in STUB_EXPECT.get(name, []):
                assert await children_of(layer, world, viewer, node, parent_type) == want, (layer.name, node, want)
            if name == "many10":
                rows = await browse_pages(layer, world, "u", "d", "recordGroup", 3)
                ns = await layer._ns(world)
                assert sorted((ns.local(i.id), bool(i.hasChildren)) for i in rows[0]) == [(f"s{i:04d}", True) for i in (1, 4, 8, 9)], layer.name
            return await check_world(layer, world, f"stub-{name}")
        finally:
            await layer.release([world])

    _assert_each_store(await on_every_store(graph_layers, run), "{store} " + name, "{store} " + name)


async def test_a_folder_with_more_stubs_than_a_window_reads_and_asks_a_window_at_a_time(graph_layers, monkeypatch) -> None:
    """No fixed cap: d holds 2005 stubs, every third over a member of d. Every `open_stubs` statement and every batch-check call on ArangoDB
    holds at most the window (`_KH_OPEN_STUBS_WINDOW`), and the browse lists each admitted stub once, with its arrow."""
    members = set(range(0, 2005, 3))
    world = many_stubs(2005, members)
    statements: list[tuple[int, int]] = []
    checked: list[int] = []
    real_run, real_admitted = ArangoHTTPProvider._kh_v3_run, ArangoHTTPProvider._kh_v3_admitted

    async def run_spy(self, name, bind, *a, **k) -> object:
        out = await real_run(self, name, bind, *a, **k)
        if name == "open_stubs":
            statements.append((bind["kh_n"], len(out)))
        return out

    async def admitted_spy(self, ids, **k) -> object:
        ids = list(ids)
        checked.append(len(ids))
        return await real_admitted(self, ids, **k)

    monkeypatch.setattr(ArangoHTTPProvider, "_kh_v3_run", run_spy)
    monkeypatch.setattr(ArangoHTTPProvider, "_kh_v3_admitted", admitted_spy)
    for layer in graph_layers:
        if _legacy(layer):
            continue
        await layer.preload([world])
        try:
            rows = await browse_pages(layer, world, "u", "d", "recordGroup", 50)
            assert rows is not None, layer.name
            ns = await layer._ns(world)
            ids = [ns.local(i.id) for i in rows[0]]
            assert len(ids) == len(set(ids)), (layer.name, "a row twice")
            assert sorted(ids) == sorted(f"s{i:04d}" for i in members), (layer.name, len(ids), len(members))
            assert all(bool(i.hasChildren) for i in rows[0]), layer.name
            if layer.name == "arango":
                window = ArangoHTTPProvider._KH_OPEN_STUBS_WINDOW
                assert statements and all(n == window and got <= window for n, got in statements), statements[:5]
                assert max(checked) <= window, max(checked)
        finally:
            await layer.release([world])
            statements.clear()
            checked.clear()


@pytest.mark.parametrize(("n", "most", "page"), [(3, 1, 7), (3, 2, 2), (250, None, 50), (2100, None, 100), (450, 300, 100)],
                         ids=["3-window1", "3-window2", "250-default", "2100-default", "450-window300"])
async def test_the_undecided_children_of_a_stub_are_listed_once_across_a_window(graph_layers, monkeypatch, n, most, page) -> None:
    """opening a stub whose ``n`` children the rules leave to the check lists each once and counts each once, across the undecided window
    (`_KH_UNDECIDED_WINDOW_MAX`), including a window below the arrow sample (`_KH_UNDECIDED_MAX`: it cut a page whose handles carried no sort key)."""
    if most is not None:
        monkeypatch.setattr(IGraphDBProvider, "_KH_UNDECIDED_WINDOW_MAX", most)
    world = stub_undecided_world(n)
    for layer in graph_layers:
        if _legacy(layer):
            continue
        await layer.preload([world])
        try:
            got = await browse_pages(layer, world, "u", "s", "record", page)
            assert got is not None, layer.name
            ns = await layer._ns(world)
            ids = [ns.local(i.id) for i in got[0]]
            assert len(ids) == len(set(ids)), (layer.name, "a row twice")
            assert sorted(ids) == [f"r{i:04d}" for i in range(n)], (layer.name, len(ids))
            assert set(got[1]) == {n} and set(got[2]) == {n}, (layer.name, sorted(set(got[1])), sorted(set(got[2])))
        finally:
            await layer.release([world])


# The statements and batch checks of one warm ArangoDB browse (`execute_aql` and `check_access` calls), (world, node, parent type): (statements,
# checks). Measured with the stub lookups (before them: 17 and 1 in the three worlds with a stub, 20 and 2 with none): the first three
# hold a stub child, so the lookups run (a statement for the page and for the frontier, and a check for what they find); the fourth has none,
# so they are skipped and the count is the one it had before them. Two statements of headroom, so that an extra one is seen, not a few.
# Every page also reads its rows' authors and last modifiers in one statement (`get_records_people_summary`, #7203), so the fourth world, which
# has no stub, is 21 statements, where it was 20.
ARANGO_BROWSE_BUDGET = {
    "refusedstub-d": (STUB_WORLDS["refusedstub"], "d", "recordGroup", (24, 2)),
    "hiddenkids-d": (STUB_WORLDS["hiddenkids"], "d", "recordGroup", (31, 3)),
    "declmemberstub-d": (DECLMEMBERSTUB, "d", "recordGroup", (27, 2)),
    "nostub-arrow-g": (ARROW, "g", "recordGroup", (21, 2)),
}


@pytest.mark.parametrize("case", sorted(ARANGO_BROWSE_BUDGET))
async def test_an_arangodb_browse_costs_no_more_statements_and_checks_than_its_budget(graph_layers, monkeypatch, case) -> None:
    """the stub lookups (`_kh_v3_open_stubs`) are a statement per page and per frontier and a check per window. A browse with no stub child
    skips them (one flag in the statements it already runs); one with stubs stays within the measured budget, so the cost cannot grow unseen."""
    world, node, parent_type, (max_statements, max_checks) = ARANGO_BROWSE_BUDGET[case]
    for layer in graph_layers:
        if layer.name != "arango":
            continue
        calls = {"statements": 0, "checks": 0}
        http = layer._provider.http_client
        real_execute, real_check = http.execute_aql, ArangoHTTPProvider.check_access

        async def execute_spy(*a, _real=real_execute, _calls=calls, **k) -> object:
            _calls["statements"] += 1
            return await _real(*a, **k)

        async def check_spy(self, *a, _real=real_check, _calls=calls, **k) -> object:
            _calls["checks"] += 1
            return await _real(self, *a, **k)

        await layer.preload([world])
        try:
            await browse_pages(layer, world, "u", node, parent_type)       # warm: schema, plans, the shared reads
            monkeypatch.setattr(http, "execute_aql", execute_spy)
            monkeypatch.setattr(ArangoHTTPProvider, "check_access", check_spy)
            await browse_pages(layer, world, "u", node, parent_type)
            monkeypatch.undo()
            assert calls["statements"] <= max_statements and calls["checks"] <= max_checks, (case, calls, (max_statements, max_checks))
        finally:
            monkeypatch.undo()
            await layer.release([world])


async def test_the_world_seed_80413_made_for_the_stub_under_a_declared_group_is_listed(graph_layers) -> None:
    """Regression: world 24 of the adversarial generator at seed 80413 (viewer u2), the world that found the under-admit: a stub A-c17 under a
    declared group A-c16 below a seed. It is checked on every store, whatever seed the run uses. Legacy leaves the stub out (the documented
    divergence): there that one finding is the whole answer."""
    world = gen.generate("adversarial", 80413, 50)[24]
    assert world.node("A-c17").placeholder and world.node("A-c16").model == "RECORD_GROUP_LEVEL", "the generator no longer makes world 24 of seed 80413"

    async def run(layer: GraphCheckLayer) -> list[KhFinding]:
        await layer.preload([world])
        try:
            found = await check_world(layer, world, "adversarial-80413-24")
            if _legacy(layer):
                known = [f for f in found if f.kind == "browse_gap" and "the stub A-c17" in f.detail]
                assert len(known) == 1 and not [f for f in _bad(found) if f not in known], _describe(_bad(found))
                return []
            return found
        finally:
            await layer.release([world])

    _assert_each_store(await on_every_store(graph_layers, run), "{store} world 24 of seed 80413", "{store} world 24 of seed 80413")


async def test_a_seed_the_walk_from_the_app_admits_is_no_seed_for_what_hangs_below_a_declaration(graph_layers) -> None:
    """FROMAPPSEED2: S is granted and the walk from the open App reaches it, so the check leaves it out as a seed and denies c below X; the browse of X, the
    flatten below X and a search for c's name list nothing, in every browse mode. FROMAPPSEED2B (S not reached from the App) is the control: c is read."""
    oracle = OracleLayer()
    assert not oracle.explain(FROMAPPSEED2, "u", ["c"])["c"].admitted
    assert oracle.explain(FROMAPPSEED2B, "u", ["c"])["c"].admitted
    for layer in graph_layers:
        await layer.preload([FROMAPPSEED2, FROMAPPSEED2B])
        try:
            assert await children_of(layer, FROMAPPSEED2, "u", "X", "record") == {}, layer.name
            assert await children_of(layer, FROMAPPSEED2, "u", "X", "record", flattened=True) == {}, layer.name
            assert await children_of(layer, FROMAPPSEED2B, "u", "X", "record") == {"c": False}, layer.name
            for world, tag in ((FROMAPPSEED2, "fromappseed2"), (FROMAPPSEED2B, "fromappseed2b")):
                bad = _bad(await check_world(layer, world, tag))
                assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([FROMAPPSEED2, FROMAPPSEED2B])


async def test_a_granted_group_that_only_belongs_to_a_declaration_is_a_seed_for_what_hangs_below_it(graph_layers) -> None:
    """GROUPBELONGS: the declared scope of a group follows hierarchy edges alone, so a group that merely belongs to a declaration is still a seed, and the
    record below it is read and listed, in the browse and in the flatten."""
    assert OracleLayer().explain(GROUPBELONGS, "u", ["g", "k"])["k"].admitted
    for layer in graph_layers:
        await layer.preload([GROUPBELONGS])
        try:
            assert await children_of(layer, GROUPBELONGS, "u", "g", "recordGroup") == {"k": False}, layer.name
            assert await children_of(layer, GROUPBELONGS, "u", "g", "recordGroup", flattened=True) == {"k": False}, layer.name
            bad = _bad(await check_world(layer, GROUPBELONGS, "groupbelongs"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([GROUPBELONGS])


async def test_a_seed_that_another_declaration_admits_is_no_seed_in_a_flatten_from_a_record_either(graph_layers) -> None:
    """TWODECL: s belongs to the declaration e, which the viewer holds, so the check admits it by the declared arm and c below it is denied. A flatten that
    starts at p (whose own declared scope is d's) reads the scope of the whole App, so it lists nothing below s that the check denies."""
    oracle = OracleLayer()
    assert not oracle.explain(TWODECL, "u", ["c"])["c"].admitted
    for layer in graph_layers:
        await layer.preload([TWODECL])
        try:
            assert "c" not in (await children_of(layer, TWODECL, "u", "p", "record", flattened=True) or {}), layer.name
            assert await children_of(layer, TWODECL, "u", "s", "record") == {}, layer.name
            bad = _bad(await check_world(layer, TWODECL, "twodecl"))
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release([TWODECL])


async def test_a_chain_top_nothing_else_lists_is_listed_under_the_app(graph_layers) -> None:
    """UNPLACED: r1's parent and own group are closed, so the App lists it; r2's own group opens, so it is listed there and not under the App; r3
    is granted but the check denies it, so it is listed nowhere."""
    async def run(layer: GraphCheckLayer) -> list[KhFinding]:
        await layer.preload([UNPLACED])
        try:
            assert await children_of(layer, UNPLACED, "u", "A", "app") == {"open": True, "r1": False}
            assert await children_of(layer, UNPLACED, "u", "open", "recordGroup") == {"r2": False}
            return await check_world(layer, UNPLACED, "unplaced")
        finally:
            await layer.release([UNPLACED])

    _assert_each_store(await on_every_store(graph_layers, run), "{store} unplaced", "{store}")


async def test_a_parent_and_grant_record_is_read_below_a_parent_read_by_its_own_grant_and_nowhere_else(graph_layers) -> None:
    """PAGSEED: dave reads the issue i1 only by his own grant, and the PARENT_AND_GRANT comment c1 (granted to his group), the file f1 in it and
    the reply c5 granted to him, by the access check and by browsing i1; never without the record's own grant or under a parent he cannot read.
    PAGSTORY: a RESTRICTED story under an epic read the same way stays closed. DECLPAG: under a member of a declared group it stays closed, as an
    OPEN child there does. PAGMEMBER: under a member that is also read below a seed it is read, as an OPEN child there is."""
    oracle = OracleLayer()
    expected = {
        (PAGSEED, "dave"): {"i1", "c1", "f1", "c5"},
        (PAGSEED, "alice"): {"P", "i1", "i2", "c1", "f1", "c3", "s1"},
        (PAGSEED, "bob"): {"P", "i1", "i2", "c2"},
        (PAGSEED, "carol"): {"i2"},
        (PAGSTORY, "dave"): {"epic"},
        (DECLPAG, "u"): {"d", "k"},
        (PAGMEMBER, "u"): {"S", "M", "C", "O"},
    }
    asked = {PAGSEED: ["P", "i1", "i2", "c1", "c2", "c3", "c4", "c5", "f1", "s1"], PAGSTORY: ["P", "epic", "story", "sub", "plain", "note"],
             DECLPAG: ["d", "k", "c"], PAGMEMBER: ["S", "M", "C", "O"]}
    for (world, who), want in expected.items():
        assert await oracle.admitted(world, who, asked[world]) == want, who
    worlds = [PAGSEED, PAGSTORY, DECLPAG, PAGMEMBER]
    for layer in graph_layers:
        await layer.preload(worlds)
        try:
            for (world, who), want in expected.items():
                assert await layer.admitted(world, who, asked[world]) == want, (layer.name, who)
            assert await children_of(layer, PAGSEED, "dave", "i1", "record") == {"c1": True}, layer.name
            assert await children_of(layer, PAGSEED, "dave", "c1", "record") == {"f1": False, "c5": False}, layer.name
            assert await children_of(layer, PAGSTORY, "dave", "epic", "record") == {}, layer.name
            bad = [f for i, world in enumerate(worlds) for f in _bad(await check_world(layer, world, f"pag-{i}"))]
            assert not bad, f"{layer.name}\n{_describe(bad)}"
        finally:
            await layer.release(worlds)
