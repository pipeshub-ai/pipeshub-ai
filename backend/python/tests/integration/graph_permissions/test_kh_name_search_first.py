"""A name search lists exactly what the full listing lists, filtered by name.

A global search with a name starts from the nodes whose name matches and walks
up from each to decide whether the user sees it, instead of listing everything
visible in the connector and filtering last. These tests hold it to the full
listing on both stores: the same rows, the same order, the same total, page by
page, for every word in the graph's names. The full listing is reached by
raising the match count over the name-first cap, which is the provider's own
fallback.

Three graphs: the scope-arms graph (every arm of the listing, with nodes whose
connectorId is another connector's or none), the acceptance graph as synced
(every node names its App) and the acceptance graph as built, where most nodes
name no App at all, so only the walks can place them.
"""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING, Any

import aiohttp
import pytest

from app.connectors.sources.localKB.handlers.kh_search import search_page
from app.services.graph_db.common.name_match import name_query_key
from app.services.graph_db.interface.graph_db_provider import IGraphDBProvider

from . import test_hidden_above_declared as hidden
from .conftest import _wipe_neo4j
from .fixture_graph import (
    ORG,
    USER_U,
    USER_V,
    _principals,
    app,
    build_fixture,
    ip,
    nr,
    perm,
    rec,
    rg,
    user_app,
)
from .loaders import arango_shape, load_into_arango, load_into_neo4j
from .test_provider_v2_search import production_shaped
from .test_provider_v3_listing_parity import PARENT_FIELDS
from .test_provider_v3_scope_arms import APP, GROUP, ITEM, KB_APP, _graph

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from app.connectors.sources.localKB.handlers.kh_search import SearchPage

pytestmark = pytest.mark.integration

SECRET = "kh-name-first-secret"


def _words(nodes: list[dict]) -> list[str]:
    names = " ".join(
        str(n["props"].get(key) or "")
        for n in nodes if n["kind"] in ("Record", "RecordGroup")
        for key in ("name", "recordName", "groupName")
    )
    words = sorted({w for w in re.findall(r"[a-z0-9]+", names.lower()) if len(w) >= 2})
    # A term inside a word and one that matches nothing.
    return [*words, "ecl", "zz-no-such-name"]


def _without_parent(rows: list[dict], multi_parent: set[str]) -> list[dict]:
    """A node with two hierarchy parents names one of them, the backend's pick."""
    return [{k: v for k, v in r.items() if r["id"] not in multi_parent or k not in PARENT_FIELDS}
            for r in rows]


def _multi_parent(edges: list[dict]) -> set[str]:
    parents: dict[str, set[str]] = {}
    for edge in edges:
        if edge["type"] == "NODE_RELATION":
            parents.setdefault(edge["to"], set()).add(edge["from"])
    return {n for n, p in parents.items() if len(p) > 1}


@pytest.fixture
def full_listing(monkeypatch) -> Callable[[Callable[[], Awaitable[Any]]], Awaitable[Any]]:
    """Run a coroutine with the name-first path switched off."""
    async def run(coro_fn: Callable[[], Awaitable[Any]]) -> Any:  # noqa: ANN401
        with monkeypatch.context() as patch:
            patch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MAX", -1)
            return await coro_fn()
    return run


@pytest.fixture(params=["neo4j", "arango"])
def provider(request, neo4j_provider, arango_provider) -> IGraphDBProvider:
    return neo4j_provider if request.param == "neo4j" else arango_provider


def _renamed(graph: tuple[list, list], names: dict[str, str]) -> tuple[list, list]:
    nodes, edges = graph
    for n in nodes:
        if n["id"] in names:
            n["props"]["recordName"] = names[n["id"]]
    return nodes, edges


def _loops() -> tuple[list, list]:
    """Three folders in a ring, so that each is a start the walk below it comes back to, with a leaf of two parents below them. Beside
    them, under names that share the word: a group that hides its children, a node nothing opens, and a granted node below it."""
    principal_nodes, principal_edges = _principals()
    ring = ["lp-f1", "lp-f2", "lp-f3"]
    nodes = [
        *principal_nodes, app(APP, "Loops", connector="DRIVE", app_group="Google Workspace"),
        rg("lp-top", "Shared top", **GROUP), rg("lp-closed", "Shared closed", hideChildren=True, **GROUP),
        *(rec(f, f"Shared ring {i}", **ITEM) for i, f in enumerate(ring)),
        rec("lp-leaf", "Shared leaf", **ITEM), rec("lp-closed-r1", "Shared under the closed one", **ITEM),
        rec("lp-gap", "Shared gap", **ITEM), rec("lp-gap-r1", "Shared under the gap", **ITEM),
        rec("lp-seed", "Shared seed", **ITEM), rec("lp-seed-r1", "Shared under the seed", **ITEM),
    ]
    opened = [(APP, "lp-top"), ("lp-top", "lp-closed"), ("lp-top", "lp-f1"), ("lp-f1", "lp-f2"), ("lp-f2", "lp-f3"), ("lp-f3", "lp-f1"),
              ("lp-f2", "lp-leaf"), ("lp-f3", "lp-leaf"), ("lp-closed", "lp-closed-r1"), ("lp-gap", "lp-gap-r1"), ("lp-seed", "lp-seed-r1")]
    edges = [
        *principal_edges, user_app(USER_U, APP), perm(USER_U, "lp-seed"), nr("lp-f1", "lp-gap"), nr("lp-gap", "lp-seed"),
        *(e for parent, child in opened for e in (nr(parent, child), ip(child, parent))),
    ]
    return nodes, edges


def _graphs() -> dict[str, tuple[list, list]]:
    return {
        "arms": _graph(), "synced": production_shaped(), "as-built": build_fixture(), "hidden": hidden._graph(), "loops": _loops(),
        # Names holding a "." and a capital sigma before one, which lowercases unlike one before a space.
        "separators": _renamed(production_shaped(), {"pl-r5": "Reachable.child", "pl-r11": "ΝΟΜΟΣ.Α second gap"}),
    }


async def _truncate_arango(settings: dict) -> None:
    base = f"{settings['url'].rstrip('/')}/_db/{settings['db']}/_api/collection"
    auth = aiohttp.BasicAuth(settings["username"], settings["password"])
    async with aiohttp.ClientSession(auth=auth) as session:
        async with session.get(f"{base}?excludeSystem=true") as resp:
            names = [c["name"] for c in (await resp.json())["result"]]
        for name in names:
            async with session.put(f"{base}/{name}/truncate") as resp:
                assert resp.status == 200, await resp.text()


@pytest.fixture(scope="module")
def load_graph(neo4j_provider, arango_provider, neo4j_settings, arango_settings) -> Callable[[str], Awaitable[dict]]:
    """Load one of the graphs into both stores, replacing the one there."""
    loaded: dict[str, Any] = {}

    async def load(name: str) -> dict:
        if loaded.get("name") != name:
            nodes, edges = _graphs()[name]
            await _wipe_neo4j(neo4j_settings)
            await _truncate_arango(arango_settings)
            await load_into_neo4j(neo4j_settings, nodes, edges)
            await load_into_arango(arango_settings, *(arango_shape(nodes, edges) if name == "arms" else (nodes, edges)))
            loaded.update(name=name, graph={"nodes": nodes, "multi_parent": _multi_parent(edges)})
        return loaded["graph"]

    return load


# --------------------------------------------------------- one connector page

@pytest.fixture
async def arms_graph(load_graph) -> dict:
    return await load_graph("arms")


async def _connector_page(prov: IGraphDBProvider, app_id: str, user: str = USER_U, org: str = ORG,
                          **overrides: Any) -> dict:  # noqa: ANN401
    access = await prov.get_knowledge_hub_access_v3(user, org)
    kwargs = {
        "app_id": app_id, "org_id": org,
        "grantee_ids": access["grantee_ids"], "gated_app_ids": access["gated_app_ids"],
        "grants_by_connector": access["by_connector"],
        "limit": 500, "flatten": True, "sort_field": "name", "sort_dir": "ASC",
        "include_total": True,
    }
    kwargs.update(overrides)
    return await prov.get_knowledge_hub_connector_page_v3(**kwargs)


@pytest.mark.parametrize("app_id", [APP, KB_APP])
async def test_a_name_search_is_the_full_listing_filtered(arms_graph, provider, full_listing, app_id) -> None:
    everything = await _connector_page(provider, app_id)
    multi = arms_graph["multi_parent"]
    for term in _words(arms_graph["nodes"]):
        filters = {"search_query": term}
        got = await _connector_page(provider, app_id, filters=filters)
        want = await full_listing(lambda f=filters: _connector_page(provider, app_id, filters=f))
        expected_ids = [r["id"] for r in everything["rows"] if term in (r["name"] or "").lower()]
        assert [r["id"] for r in got["rows"]] == expected_ids, term
        assert _without_parent(got["rows"], multi) == _without_parent(want["rows"], multi), term
        assert (got["total"], got.get("counts")) == (want["total"], want.get("counts")), term


def _starts(nodes: list[dict], edges: list[dict]) -> list[tuple[str, str]]:
    """Every group, and every record something hangs below, as a listing's start."""
    parents = {e["from"] for e in edges if e["type"] == "NODE_RELATION"}
    return [(n["id"], "recordGroup" if n["kind"] == "RecordGroup" else "folder") for n in nodes
            if n["kind"] == "RecordGroup" or (n["kind"] == "Record" and n["id"] in parents)]


@pytest.mark.parametrize(("graph", "max_depth"), [
    ("arms", 50), ("arms", 2), ("synced", 50), ("as-built", 50), ("hidden", 50), ("loops", 50), ("loops", 2)])
async def test_a_name_search_inside_a_folder_is_its_full_listing_filtered(load_graph, provider, monkeypatch, graph, max_depth) -> None:
    """From every group and folder and for both viewers, the walk up from each match lists what the walk down lists under that name.
    Three of the words found below each start, spread over them, and one that is not there."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MIN_BELOW", 1)
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_BELOW_PER_MATCH", 0)
    loaded = await load_graph(graph)
    nodes, edges = _graphs()[graph]
    app_of = {n["id"]: n["props"].get("connectorId") for n in nodes}
    name_first, read, listed = provider._kh_v3_name_matches, 0, 0

    async def counted(*args: Any, **kwargs: Any) -> list[str] | None:  # noqa: ANN401
        nonlocal read
        read += 1
        return await name_first(*args, **kwargs)

    monkeypatch.setattr(provider, "_kh_v3_name_matches", counted)
    for user, org in [(hidden.USER, hidden.ORG)] if graph == "hidden" else [(USER_U, ORG), (USER_V, ORG)]:
        for start_id, start_type in _starts(nodes, edges):
            app_id = app_of[start_id] or APP
            page = {"user": user, "org": org, "start_id": start_id, "start_type": start_type, "max_depth": max_depth}
            everything = (await _connector_page(provider, app_id, **page))["rows"]
            here = [w for w in _words(nodes) if any(w in (r["name"] or "").lower() for r in everything)]
            other = next(w for w in _words(nodes) if w not in here)
            for term in [*here[::max(1, len(here) // 3)][:3], other]:
                got = await _connector_page(provider, app_id, **page, filters={"search_query": term})
                # A stub holds no content, so a search never lists one.
                want = [r for r in everything if term in (r["name"] or "").lower() and not r.get("isPlaceholder")]
                case = (user, start_id, term)
                assert _without_parent(got["rows"], loaded["multi_parent"]) == _without_parent(want, loaded["multi_parent"]), case
                assert got["total"] == len(want), case
                listed += len(want)
    # The searches took the walk under test, and it had something to list (the hidden graph shows this viewer nothing).
    assert read
    assert (listed == 0) is (graph == "hidden")


async def test_a_file_inside_a_folder_is_found_by_its_name_with_the_ending(load_graph, provider, monkeypatch) -> None:
    """The walk up starts from the names of the folder's connector, which must match a file's ending as the listing's own filter does.
    The same file is not found from a folder it does not lie below."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MIN_BELOW", 1)
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_BELOW_PER_MATCH", 0)
    await load_graph("loops")
    await provider.batch_upsert_nodes([{"id": "lp-leaf", "orgId": ORG, "name": "Shared leaf", "isFile": True, "extension": "Txt"}], "files")
    for start, start_type, term, want in (
        ("lp-f1", "folder", "shared leaf.txt", ["lp-leaf"]), ("lp-top", "recordGroup", "SHARED LEAF.T", ["lp-leaf"]),
        ("lp-f1", "folder", "shared leaf.pdf", []), ("lp-gap", "folder", "shared leaf.txt", []),
    ):
        filters = {"search_query": term}
        got = await _connector_page(provider, APP, start_id=start, start_type=start_type, filters=filters)
        with monkeypatch.context() as patch:
            patch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MIN_BELOW", 10**9)      # the walk down
            full = await _connector_page(provider, APP, start_id=start, start_type=start_type, filters=filters)
        assert [r["id"] for r in got["rows"]] == [r["id"] for r in full["rows"]] == want, (start, term)
        assert got["total"] == len(want), (start, term)


async def test_a_name_search_from_a_folder_on_a_ring_lists_the_nodes_it_may_and_no_other(load_graph, provider, monkeypatch) -> None:
    """Known rows, not a comparison: what the ring opens, and nothing the closed group hides or the gap holds. A listing leaves out its start."""
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_MIN_BELOW", 1)
    monkeypatch.setattr(IGraphDBProvider, "_KH_NAME_FIRST_BELOW_PER_MATCH", 0)
    await load_graph("loops")
    page = {"start_type": "folder", "filters": {"search_query": "shared"}}
    for start in ("lp-f1", "lp-f2", "lp-f3"):
        got = {r["id"] for r in (await _connector_page(provider, APP, start_id=start, **page))["rows"]}
        assert got == {"lp-f1", "lp-f2", "lp-f3", "lp-leaf"} - {start}, start
    top = await _connector_page(provider, APP, start_id="lp-top", start_type="recordGroup", filters=page["filters"])
    assert {r["id"] for r in top["rows"]} == {"lp-closed", "lp-f1", "lp-f2", "lp-f3", "lp-leaf"}


async def test_a_file_is_found_by_its_name_with_the_ending(arms_graph, provider, full_listing) -> None:
    """A record is named without its file's ending, which its File node holds under the record's id."""
    everything = await _connector_page(provider, APP)
    named = [r for r in everything["rows"] if r["nodeType"] == "record" and re.fullmatch(r"[A-Za-z0-9 _-]+", r["name"] or "")]
    row = next(r for r in named if [x["name"].lower() for x in named].count(r["name"].lower()) == 1)
    await provider.batch_upsert_nodes([{"id": row["id"], "orgId": ORG, "name": row["name"], "isFile": True, "extension": "Txt"}], "files")
    for term, want in ((f"{row['name']}.txt", [row["id"]]), (f"{row['name'].upper()}.T", [row["id"]]), (f"{row['name']}.pdf", [])):
        filters = {"search_query": term}
        got = await _connector_page(provider, APP, filters=filters)
        full = await full_listing(lambda f=filters: _connector_page(provider, APP, filters=f))
        assert [r["id"] for r in got["rows"]] == [r["id"] for r in full["rows"]] == want, term
        assert got["total"] == len(want), term


async def test_a_listing_reads_no_property_key_neo4j_has_never_stored(arms_graph, neo4j_provider, full_listing,
                                                                      caplog) -> None:
    """Neo4j attaches a notification to each query that reads a property key no node has ever held, and the driver logs it
    with the whole query on every run. The schema registers ``accessOnly`` before any group carries it (this graph has
    none)."""
    caplog.set_level(logging.WARNING, logger="neo4j.notifications")
    kwargs = {"filters": {"search_query": "item"}}
    await _connector_page(neo4j_provider, APP, **kwargs)
    await full_listing(lambda: _connector_page(neo4j_provider, APP, **kwargs))
    assert not [r for r in caplog.records if "property `accessOnly` does not exist" in r.getMessage()]


async def test_a_name_search_reads_separators_as_spaces(load_graph, provider, full_listing) -> None:
    """Names join words with "-", "_" or "." and a query may too: on both sides each reads as a space,
    so "group granted" finds "group-granted", and the hyphenated query still finds it as before.
    A final sigma reads as a sigma, so "νομος α" finds "ΝΟΜΟΣ.Α" and "νομος" finds it too."""
    await load_graph("separators")
    app_id = "pl-app"
    everything = await _connector_page(provider, app_id)
    for term in (
        "group granted", "group-granted", "group_granted", "granted.group", "in group granted",
        "reachable child", "reachable.child", "reachable-child", "νομος α", "ΝΟΜΟΣ Α", "νομος", "νομοσ.α",
    ):
        filters = {"search_query": term}
        got = await _connector_page(provider, app_id, filters=filters)
        want = await full_listing(lambda f=filters: _connector_page(provider, app_id, filters=f))
        expected_ids = [r["id"] for r in everything["rows"]
                        if name_query_key(term) in name_query_key(r["name"] or "")]
        assert expected_ids, term
        assert [r["id"] for r in got["rows"]] == expected_ids, term
        assert [r["id"] for r in want["rows"]] == expected_ids, term


async def test_a_hidden_group_hides_its_declared_group_from_a_name_search(load_graph, provider, full_listing) -> None:
    """A granted declared group below a group that hides its children stays out."""
    graph = await load_graph("hidden")
    page = {"user": hidden.USER, "org": hidden.ORG}
    for term in _words(graph["nodes"]):
        kwargs = {**page, "filters": {"search_query": term}}
        got = await _connector_page(provider, hidden.APP, **kwargs)
        want = await full_listing(lambda k=kwargs: _connector_page(provider, hidden.APP, **k))
        assert [r["id"] for r in got["rows"]] == [r["id"] for r in want["rows"]], term
    code = await _connector_page(provider, hidden.APP, **page, filters={"search_query": "code"})
    assert code["rows"] == []


@pytest.mark.parametrize(("sort_field", "sort_dir"), [("name", "DESC"), ("updatedAt", "DESC"), ("nodeType", "ASC")])
async def test_a_name_search_keeps_every_sort(arms_graph, provider, full_listing, sort_field, sort_dir) -> None:
    for term in ("declared", "item", "group", "ecl"):
        kwargs = {"filters": {"search_query": term}, "sort_field": sort_field, "sort_dir": sort_dir}
        got = await _connector_page(provider, APP, **kwargs)
        want = await full_listing(lambda k=kwargs: _connector_page(provider, APP, **k))
        assert [r["id"] for r in got["rows"]] == [r["id"] for r in want["rows"]], term


async def test_a_name_search_with_other_filters(arms_graph, provider, full_listing) -> None:
    for filters in ({"search_query": "item", "node_types": ["record"]},
                    {"search_query": "group", "node_types": ["recordGroup"]},
                    {"search_query": "declared", "record_types": ["FILE"]}):
        got = await _connector_page(provider, APP, filters=filters)
        want = await full_listing(lambda f=filters: _connector_page(provider, APP, filters=f))
        assert [r["id"] for r in got["rows"]] == [r["id"] for r in want["rows"]], filters
        assert got["total"] == want["total"], filters


async def test_a_name_search_pages_by_cursor_like_the_full_listing(arms_graph, provider, full_listing) -> None:
    """Pages of two, resumed from each page's last row: no gap, no repeat."""
    async def walk() -> list[str]:
        seen: list[str] = []
        after = None
        for _ in range(30):
            page = await _connector_page(provider, APP, limit=2, after=after,
                                         filters={"search_query": "e"}, include_total=after is None)
            seen.extend(r["id"] for r in page["rows"])
            if not page["hasMore"]:
                return seen
            last = page["rows"][-1]
            after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        pytest.fail("paging never finished")

    got = await walk()
    want = await full_listing(walk)
    assert got == want
    assert len(got) == len(set(got)) > 4


# ----------------------------------------------------------- global search

@pytest.fixture(params=["synced", "as-built"])
async def acceptance_graph(request, load_graph) -> dict:
    return await load_graph(request.param)


async def _search(prov: IGraphDBProvider, user: str, term: str, limit: int, token: str | None = None) -> "SearchPage":
    return await search_page(
        prov, user_key=user, user_id=user, org_id=ORG, secret=SECRET, limit=limit,
        filters={"search_query": term}, cursor_token=token,
    )


async def _all_pages(prov: IGraphDBProvider, user: str, term: str, limit: int) -> tuple[list[list[str]], int | None]:
    page = await _search(prov, user, term, limit)
    pages, total = [[r["id"] for r in page.rows]], page.total
    for _ in range(100):
        if not page.next_cursor:
            return pages, total
        page = await _search(prov, user, term, limit, page.next_cursor)
        pages.append([r["id"] for r in page.rows])
    pytest.fail("paging never finished")


@pytest.mark.parametrize("user", [USER_U, USER_V])
async def test_a_global_name_search_pages_like_the_full_listing(acceptance_graph, provider, full_listing, user) -> None:
    for term in _words(acceptance_graph["nodes"]):
        got = await _all_pages(provider, user, term, 3)
        want = await full_listing(lambda t=term: _all_pages(provider, user, t, 3))
        assert got == want, term
        flat = [i for page in got[0] for i in page]
        assert len(flat) == len(set(flat)), term
