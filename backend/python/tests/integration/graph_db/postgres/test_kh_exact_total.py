"""The total of a listing whose totals are not capped (the Labs flag ENABLE_KH_EXACT_TOTALS on): the number of rows its pages list, told with the page where counting them is quick, and where it is not when the
exact one is asked for (``exact_total``). Until then the page says at least how many, and its rows are the same."""
from __future__ import annotations

import asyncio
import itertools
import logging

import pytest

from app.connectors.sources.localKB.handlers.knowledge_hub_service import (
    KnowledgeHubService,
)
from app.services.graph_db.postgres import kh_browse, kh_listing
from app.services.graph_db.postgres.kg import counts, drainer
from app.services.graph_db.postgres.kg.drainer import drain_org
from tests.permissions.kh_layer import _Config

from .pg_support import exact_totals, new_org, slow_but, slow_counts, statements
from .test_kg_derivation import edge
from .test_kg_read import _admin, _bound
from .test_kh_listing_flat import (
    _channels,
    _maze,
    _seed_states,
    asks,
    ctx,
    flip,
    prov,
    seed,
    seed_folder,
    walk,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


@pytest.fixture(autouse=True)
def _flag_on(monkeypatch) -> None:
    exact_totals(monkeypatch)

# Limits under which no listing here ends in the windows of a page, nor under the cap: its total is a count of its own.
LONG = {"COUNT_CAP": 3, "COUNT_SCAN": 5, "NAME_HITS_MAX": 1, "WINDOW_MAX": 6, "ADMITTED_WINDOW_MAX": 6, "NEAR_MAX": -1, "NEAR_PROBE": 5, "BELOW_S": 0}
FILTERS = [{}, {"node_types": ["folder"]}, {"record_types": ["MAIL"]}, {"only_containers": True}, {"search_query": "e"}, {"search_query": "note"}, {"search_query": "zzz"},
           {"updated_at": {"gte": 1010, "lte": 1040}}, {"size": {"gte": 100}}, {"indexing_status": ["FAILED"]}, {"indexing_status": ["COMPLETED", "QUEUED"]},
           {"indexing_status": ["COMPLETED"], "search_query": "e"}, {"indexing_status": ["COMPLETED"], "record_types": ["FILE"], "updated_at": {"gte": 1003}}]


def _long(monkeypatch, **more) -> None:
    for name, value in {**LONG, **more}.items():
        monkeypatch.setattr(kh_listing, name, value)


@pytest.mark.parametrize(("world", "counted_by"), [("states", "kg.listing_exact"), ("hiders", "kg.listing_exact"), ("below", "kg.listing_exact_below"), ("unhidden", "kg.listing_near_cut"),
                                                     ("unsettled", "kg.listing_exact_below")])
async def test_the_total_is_the_number_of_rows_the_pages_list(pg_db, monkeypatch, world, counted_by) -> None:
    """A connector whose records are in several indexing states, one with groups that hide their children, and what lies below two starts of one (past closed, deleted and hiding nodes, and by links):
    with every filter and in two orders, the total is what the pages list one after the other, at once or asked for; a page that may not count that many says at least, or the same. ``unsettled``: below
    the same starts, while the access of two folders is read again: kg's classes still open both, the access check one of them, whether or not a filter keeps the folders. ``unhidden``: with no hiding node,
    so that an index alone tells what is below them."""
    p, org = prov(pg_db), new_org()
    starts: list[dict] = [{}]
    if world == "states":
        may = [*sorted(await _seed_states(p, pg_db, org))[::2], "r0013", "r0039"]
    elif world == "hiders":
        may = await _channels(p, pg_db, org)
    else:
        may = [*await _maze(p, pg_db, org, hides=world != "unhidden"), "t1"]
        with ctx(org):      # s02, below a closed folder by its stored path (a PARENT_CHILD parent is the first), hangs from an open one too, and t1 is below it
            await p.batch_upsert_nodes([{"_key": "t1", "recordName": "note t1", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "indexingStatus": "COMPLETED",
                                         "sourceLastModifiedTimestamp": 1020, "sizeInBytes": 500}], "records")
            await p.batch_create_edges([edge("open", "records", "s02", "records", relationshipType="ATTACHMENT"), edge("s02", "records", "t1", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
            await p.batch_create_edges([edge("u1", "users", "t1", "records", type="USER", role="READER")], "permission")
        await flip(pg_db, org)
        starts = [{"app_id": "", "start_id": "start", "start_type": "recordGroup"}, {"app_id": "", "start_id": "open", "start_type": "record"}]
        if world == "unsettled":
            await _admin("INSERT INTO kg.scope_classes (org_id, id, app_sk, clauses, hash) SELECT $1, 990001, k.sk, '[[]]', decode(md5('everyone'), 'hex') FROM kg.node_keys k "
                         "WHERE k.org_id = $1 AND k.coll = 1 AND k.id = 'app1'", org)
            await _admin("UPDATE kg.records SET fence_job = 1, class_id = CASE id WHEN 'shut' THEN 990001 ELSE class_id END WHERE org_id = $1 AND coll = 3 AND id IN ('shut', 'deep')", org)
    await counts.run(pg_db, org)      # tell a page how many rows the connector holds
    at_least = 0
    with statements(monkeypatch) as seen:
        for at in starts:
            for order in ({"sort_field": "updatedAt", "sort_dir": "DESC"}, {"sort_field": "name", "sort_dir": "ASC"}):
                for f in FILTERS:
                    kw = {"granted_ids": may, "filters": f, **at, **order}
                    want, _, _ = await walk(p, org, 7, **kw)
                    for inline, asked in ((True, False), (False, True), (False, False)):
                        with monkeypatch.context() as m, ctx(org):
                            _long(m, COUNT_CAP=5, COUNT_QUICK_S=60, **({} if inline else {"EXACT_INLINE": 0}))      # up to four rows of a world are the access check's to decide
                            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=3, exact_total=asked)
                        case, capped = (at, order, f, inline, asked, page["total"], len(want)), bool(page.get("totalCapped"))
                        assert [r["id"] for r in page["rows"]] == want[:3], case
                        assert sum(page["counts"].values()) == page["total"], case
                        assert not ((asked or inline) and capped) and (page["total"] <= len(want) if capped else page["total"] == len(want)), case
                        at_least += capped
                    if page["hasMore"]:      # a later page has met none of the rows before it: it counts them all, of a start with few rows too
                        with ctx(org):
                            after = {k: page["rows"][-1][k] for k in ("nullRank", "sortKey", "id")}
                            late = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=3, after=after, exact_total=True)
                        assert (late["total"], bool(late.get("totalCapped"))) == (len(want), False), (at, order, f, late["total"], len(want))
        if world == "unsettled":      # a page's own count hands the access check no more rows than UNDECIDED_MAX either, those its filter drops included: it says at least, until it is asked
            kw = {"granted_ids": may, "filters": {"size": {"gte": 100}}, **starts[0]}
            want, _, _ = await walk(p, org, 7, **kw)
            for asked in (False, True):
                with monkeypatch.context() as m, ctx(org):
                    _long(m, COUNT_CAP=5, UNDECIDED_MAX=1)
                    page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw), limit=3, exact_total=asked)
                assert (page["total"] == len(want), bool(page.get("totalCapped"))) == (asked, not asked), (asked, page["total"], len(want))
    assert at_least and seen[counted_by], (at_least, seen)


@pytest.mark.parametrize("asked", [False, True])
@pytest.mark.parametrize("filters", [{}, {"record_types": ["FILE"]}, {"indexing_status": ["COMPLETED"]}, {"search_query": "e"}], ids=["no_filter", "type", "status", "name"])
async def test_a_count_that_takes_too_long_is_ended_and_the_page_says_at_least(pg_db, monkeypatch, filters, asked) -> None:
    """It ends in the page's own transaction, which goes on to the capped total and the rest of the page."""
    p, org = prov(pg_db), new_org()
    may = sorted(await _seed_states(p, pg_db, org))
    await counts.run(pg_db, org)
    kw = asks(org, granted_ids=may, filters=filters)
    _long(monkeypatch)
    with ctx(org):
        whole = await p.get_knowledge_hub_connector_page_v3(**kw, limit=2)
        slow_counts(monkeypatch)
        t0 = asyncio.get_running_loop().time()
        page = await p.get_knowledge_hub_connector_page_v3(**kw, limit=2, exact_total=asked)
    assert asyncio.get_running_loop().time() - t0 < 30
    assert not whole.get("totalCapped") and page["totalCapped"] is True and 2 <= page["total"] < whole["total"]
    assert page["rows"] == whole["rows"] and page["hasMore"]


async def test_a_start_of_many_rows_says_at_least_from_the_first_of_their_paths(pg_db, monkeypatch) -> None:
    """Up to the cap, and by the index the exact total is counted in: counted in windows, each row's parents were asked their way up, thousands of reads of the disk when nothing is in memory. With no row
    past the cap they are all counted, and the total is the exact one."""
    p, org = prov(pg_db), new_org()
    may = await _maze(p, pg_db, org, hides=False)
    await counts.run(pg_db, org)
    at = {"granted_ids": may, "app_id": "", "start_id": "start", "start_type": "recordGroup"}
    for f in ({}, {"record_types": ["FILE"]}):
        want, _, _ = await walk(p, org, 7, **at, filters=f)
        for cap in (3, len(want) - 1, len(want) + 20):      # (the rows below a closed folder are of the first that many too, and not of the total)
            with monkeypatch.context() as m, statements(m) as seen, ctx(org):
                _long(m, COUNT_CAP=cap, EXACT_INLINE=0)
                page = await p.get_knowledge_hub_connector_page_v3(**asks(org, **at, filters=f), limit=1)
            assert seen["kg.listing_near_cut"] == 1 and not seen["kg.listing_tally"], (f, cap, seen)
            assert page["total"] == len(want) and not page.get("totalCapped") if cap > len(want) else 1 <= page["total"] <= cap and page["totalCapped"], (f, cap, page["total"], len(want))


@pytest.mark.parametrize(("at", "filters"), [*itertools.product(["a_connector", "a_start"], [{}, {"record_types": ["FILE"]}, {"indexing_status": ["COMPLETED"]}, {"search_query": "e"}]),
                                             ("a_node", {}), ("a_node", {"record_types": ["FILE"]})])
@pytest.mark.parametrize("exact", [True, False], ids=["exact", "capped"])
async def test_the_rows_of_a_page_wait_for_no_read_of_its_total(pg_db, monkeypatch, at, filters, exact) -> None:
    """Whatever a page reads for its total alone may take as long as it likes (a disk that other work keeps busy): the page says at least as many as it lists, and is otherwise the page without a total.
    So it is with the Labs flag on and off."""
    exact_totals(monkeypatch, on=exact)
    p, org = prov(pg_db), new_org()
    if at == "a_connector":
        kw = {"granted_ids": sorted(await _seed_states(p, pg_db, org))}
    elif at == "a_start":
        kw = {"granted_ids": await _maze(p, pg_db, org), "app_id": "", "start_id": "start", "start_type": "recordGroup"}
    else:
        kids = [f"c{i:04d}" for i in range(12)]
        await seed_folder(p, pg_db, org, 12, readable_kids=kids)
        monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
        kw = {"granted_ids": ["fold", *kids], "app_id": "", "start_id": "fold", "start_type": "folder", "flatten": False}
    await counts.run(pg_db, org)
    _long(monkeypatch)
    with statements(monkeypatch) as rows_alone, ctx(org):
        bare = await p.get_knowledge_hub_connector_page_v3(**asks(org, **kw, filters=filters), limit=2, include_total=False)
    rows_alone["kg.listing_narrow"] += 1      # (a page with a total finds the rows of a filter without looking at the order first)
    slow = slow_but(monkeypatch, rows_alone)
    with ctx(org):
        page = await asyncio.wait_for(p.get_knowledge_hub_connector_page_v3(**asks(org, **kw, filters=filters), limit=2), 10)
    assert page["rows"] == bare["rows"] and page["hasMore"] and page["total"] >= 3
    if not exact and at == "a_connector" and "search_query" in filters:      # (the capped total of a search is told by what its rows read)
        assert not slow, slow
    else:
        assert slow and page["totalCapped"] is True, "the total read nothing of its own"


@pytest.mark.parametrize(("grants", "read", "unread"), [("few", "kg.listing_count", "kg.listing_exact"), ("many", "kg.listing_exact", "kg.listing_count")])
async def test_with_no_filter_the_viewers_own_grants_are_looked_up_unless_they_are_many(pg_db, monkeypatch, grants, read, unread) -> None:
    """What the classes open is told by the counters and each own grant is a lookup, until as many lookups cost more than reading the connector's index in a row: the same total either way."""
    p, org = prov(pg_db), new_org()
    may = sorted(await _seed_states(p, pg_db, org))[::2]
    await counts.run(pg_db, org)
    want, _, _ = await walk(p, org, 7, granted_ids=may)
    _long(monkeypatch, **({"EXACT_KEY": 0} if grants == "few" else {}))      # half of its 40 rows are granted, each to the viewer alone
    for asked in (False, True):
        with statements(monkeypatch) as seen, ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=may), limit=2, exact_total=asked)
        assert (page["total"], bool(page.get("totalCapped")), seen[read] > 0, seen[unread]) == (len(want), False, True, 0), (asked, seen)


@pytest.mark.parametrize("kg", ["not_served", "by_window"])
async def test_an_exact_total_asks_the_access_check_about_more_rows(pg_db, monkeypatch, kg) -> None:
    """Of a connector kg does not serve yet, or of too many classes to read at once, the check decides row by row: the first COUNT_SCAN of them for a page, up to COUNT_CAP for the exact total."""
    p, org = prov(pg_db), new_org()
    may = sorted(await _seed_states(p, pg_db, org))[::2]
    if kg == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    else:
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    for f in ({}, {"search_query": "e"}, {"record_types": ["FILE"]}, {"indexing_status": ["COMPLETED"]}):
        want, _, _ = await walk(p, org, 7, granted_ids=may, filters=f)
        for asked in (False, True):
            for after in (None, {"nullRank": 0, "sortKey": "", "id": ""}):      # from the first page and from a later one
                with monkeypatch.context() as m, ctx(org):
                    _long(m, COUNT_CAP=10_000)
                    page = await p.get_knowledge_hub_connector_page_v3(**asks(org, granted_ids=may, filters=f), limit=2, after=after, exact_total=asked)
                assert bool(page.get("totalCapped")) is not asked and (page["total"] == len(want) if asked else page["total"] < len(want)), (f, asked, after, page["total"], len(want))


async def test_an_exact_total_waits_for_a_syncs_changes_to_be_copied(pg_db, monkeypatch) -> None:
    """While they wait nothing is decided by class, and the total is that of a sample: asked for the exact one, the request reads again once they are copied, and gives up after EXACT_WAIT_S."""
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=9)
    _long(monkeypatch)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "r0010", "recordName": "Changed"}], "records")

    async def ask(**kw) -> dict:
        with ctx(org):
            return await p.get_knowledge_hub_connector_page_v3(**asks(org, granted=9), limit=2, **kw)

    waiting, only_waits = asyncio.Event(), drainer.only_waits

    async def seen(*a) -> bool:
        waits = await only_waits(*a)
        if waits:
            waiting.set()
        return waits
    monkeypatch.setattr(drainer, "only_waits", seen)

    async def copied() -> None:
        await waiting.wait()
        with _bound(org):
            await drain_org(pg_db, org)
    assert (await ask())["totalCapped"] is True
    with monkeypatch.context() as m:
        m.setattr(kh_listing, "EXACT_WAIT_S", 0.2)
        assert (await ask(exact_total=True))["totalCapped"] is True
    waiting.clear()
    monkeypatch.setattr(kh_listing, "EXACT_WAIT_S", 10)
    page, _ = await asyncio.gather(ask(exact_total=True), copied())
    assert page["total"] == 9 and not page.get("totalCapped") and [r["id"] for r in page["rows"]] == ["r0000", "r0001"]


@pytest.mark.parametrize("parent", [{"parent_id": "app1", "parent_type": "app"}, {}], ids=["a_connector", "every_connector"])
async def test_the_service_says_when_an_exact_total_can_be_asked_for_and_keeps_it_for_the_next_pages(pg_db, monkeypatch, parent) -> None:
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 12, readable=9, promote=False)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com", "userId": "uid1"}], "users")
    await flip(pg_db, org)
    _long(monkeypatch, EXACT_INLINE=0)
    service = KnowledgeHubService(logging.getLogger("kh-exact"), p, _Config())

    async def ask(**kw) -> tuple[list[str], tuple[int, bool, bool], str | None]:
        with ctx(org):
            page = await service.get_nodes(user_id="uid1", org_id=org, flattened=True, limit=2, sort_by="name", sort_order="asc", q="r", **parent, **kw)
        assert page.success, page.error
        total = page.pagination
        return [i.id for i in page.items], (total.totalItems, total.totalCapped, total.exactTotalAvailable), total.nextCursor
    rows, total, cursor = await ask()
    assert rows == ["r0000", "r0001"] and total == (3, True, True)
    assert (await ask(include=["exactTotal"]))[:2] == (rows, (9, False, False))
    later, total, cursor = await ask(include=["exactTotal"], cursor=cursor)      # the cursor carries the lower bound: counted again
    assert later == ["r0002", "r0003"] and total == (9, False, False)
    assert (await ask(cursor=cursor))[:2] == (["r0004", "r0005"], (9, False, False))      # the cursor carries the exact one
    exact_totals(monkeypatch, on=False)
    assert (await ask(include=["exactTotal"]))[:2] == (rows, (3, True, False))


def test_a_capped_count_adds_up_to_the_cap_with_no_type_below_zero() -> None:
    def rows(*n: int) -> list[dict]:
        return [{"kind": k, "folder": f, "n": x} for (k, f), x in zip(((1, False), (1, True), (2, False)), n, strict=True)]
    assert kh_listing.capped_counts(rows(5_900, 6_000, 6_000), 10_000) == ({"record": 5_900, "folder": 0, "recordGroup": 4_100}, True)
    assert kh_listing.capped_counts(rows(9_000, 1_001, 0), 10_000) == ({"record": 8_999, "folder": 1_001, "recordGroup": 0}, True)
    assert kh_listing.capped_counts(rows(1, 2, 3), 10_000) == ({"record": 1, "folder": 2, "recordGroup": 3}, False)
