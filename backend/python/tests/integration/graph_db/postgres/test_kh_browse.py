"""The browse of one node on PostgreSQL: the children by a hierarchy edge that the viewer may open, their order, total and arrows, the bound on how many it holds, the plans of its statements and the
organisation it reads."""
from __future__ import annotations

import asyncio
import json
import os
import re

import pytest

from app.exceptions.graph_db_exceptions import KnowledgeHubListingTooLarge
from app.services.graph_db.postgres import kh_browse, kh_listing
from app.services.graph_db.postgres.kg import grant_marks, net
from app.services.graph_db.postgres.kg import listing as kgl
from app.services.graph_db.postgres.kg import read as kg_read
from tests.support import plan_gate

from .pg_support import KG_TABLES, exact_totals, new_org, run_kg_analyze, slow_counts
from .test_kg_read import _vacuum_all_visible
from .test_kh_listing_flat import (
    _admin,
    _generic_plan,
    _nodes,
    _open_to_all,
    ctx,
    edge,
    flip,
    prov,
    seed_folder,
)

pytestmark = [pytest.mark.integration, pytest.mark.timeout(300)]


async def flat_arrows(p, org: str, granted: list[str]) -> dict[str, bool]:
    """The arrows of All Records for the connector: each group's and folder's is on exactly when a browse of it lists something."""
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=granted, limit=50)
    return {r["id"]: r["hasChildren"] for r in page["rows"]}


async def browse(p, org: str, start: str, granted: list[str], *, start_type: str = "folder", **kw) -> dict:
    with ctx(org):
        return await p.get_knowledge_hub_connector_page_v3(
            app_id="", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=granted, limit=kw.pop("limit", 50), flatten=False, start_id=start, start_type=start_type,
            include_scope=True, **kw)


KIDS = [f"c{i:04d}" for i in range(8)]


async def test_a_browse_lists_the_children_the_viewer_may_open_with_their_total_and_arrows(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS[1:6])
    page = await browse(p, org, "fold", ["fold", *KIDS[1:6]])
    assert [r["id"] for r in page["rows"]] == KIDS[1:6] and page["total"] == 5 and page["counts"] == {"record": 5}
    assert page["scope"]["admitted"] is True and not page["hasMore"] and all(r["hasChildren"] is False for r in page["rows"])


async def test_a_browse_pages_by_keyset_in_every_sort_and_both_directions(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS)
    for field in ("name", "updatedAt", "createdAt", "sizeInBytes"):
        for order in ("ASC", "DESC"):
            seen, after = [], None
            for _ in range(10):
                page = await browse(p, org, "fold", ["fold", *KIDS], limit=3, sort_field=field, sort_dir=order, after=after)
                seen += [r["id"] for r in page["rows"]]
                if not page["hasMore"]:
                    break
                last = page["rows"][-1]
                after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
            assert sorted(seen) == KIDS and len(seen) == len(set(seen)), (field, order)
            tail = page["rows"][-1]
            back = await browse(p, org, "fold", ["fold", *KIDS], limit=3, sort_field=field, sort_dir=order, after={"nullRank": tail["nullRank"], "sortKey": tail["sortKey"], "id": tail["id"]}, direction="prev")
            assert [r["id"] for r in back["rows"]] == seen[-4:-1], (field, order)      # the three rows just before the boundary, in page order


async def test_a_browse_holds_at_most_its_bound_of_children(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 6, readable_kids=KIDS[:6])
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 6)
    assert len((await browse(p, org, "fold", ["fold", *KIDS[:6]]))["rows"]) == 6          # at the bound
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    with pytest.raises(KnowledgeHubListingTooLarge):                                       # one past it, in a sort the index does not serve
        await browse(p, org, "fold", ["fold", *KIDS[:6]], sort_field="sizeInBytes")
    assert len((await browse(p, org, "fold", ["fold", *KIDS[:6]]))["rows"]) == 6          # one past it, by name: read in index order


async def test_a_node_the_viewer_may_not_open_or_that_is_another_organisations_is_not_browsed(pg_db) -> None:
    p, mine, theirs = prov(pg_db), new_org(), new_org()
    await seed_folder(p, pg_db, mine, 3, readable_kids=[])
    await seed_folder(p, pg_db, theirs, 3, readable_kids=["c0001"])
    closed = await browse(p, mine, "c0001", ["fold"], start_type="record")
    assert closed["rows"] == [] and closed["scope"]["admitted"] is False
    with ctx(mine):
        other = await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=theirs, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["fold", "c0001"], flatten=False,
                                                            start_id="fold", start_type="folder", include_scope=True)
    assert other["rows"] == [] and other["scope"]["admitted"] is False
    with ctx(mine):      # the session's organisation holds no such node: nothing of the other's is read
        assert (await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=mine, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["fold"], flatten=False, start_id="fold",
                                                            start_type="folder", include_scope=True))["scope"]["admitted"] is True
    only_theirs = new_org()
    with ctx(only_theirs):
        assert (await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=only_theirs, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["fold"], flatten=False, start_id="fold",
                                                            start_type="folder", include_scope=True))["scope"]["admitted"] is False


async def test_the_same_children_are_listed_when_kg_does_not_serve_the_connector(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS[2:7])
    served = await browse(p, org, "fold", ["fold", *KIDS[2:7]])
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    walked = await browse(p, org, "fold", ["fold", *KIDS[2:7]])
    assert [r["id"] for r in served["rows"]] == [r["id"] for r in walked["rows"]] == KIDS[2:7] and served["total"] == walked["total"] == 5


async def test_a_placeholder_is_listed_only_on_the_way_to_something_the_viewer_may_read(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, {"_key": "stubA", "recordName": "A", "isPlaceholder": True}, {"_key": "leaf", "recordName": "Leaf"},
                {"_key": "stubB", "recordName": "B", "isPlaceholder": True}, {"_key": "nope", "recordName": "Nope"}]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([edge("fold", "records", "stubA", "records", relationshipType="PARENT_CHILD"), edge("stubA", "records", "leaf", "records", relationshipType="PARENT_CHILD"),
                                    edge("fold", "records", "stubB", "records", relationshipType="PARENT_CHILD"), edge("stubB", "records", "nope", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge(r["_key"], "records", "g1", "recordGroups") for r in recs], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in ("fold", "stubA", "stubB", "leaf")], "permission")
    await flip(pg_db, org)
    page = await browse(p, org, "fold", ["fold", "stubA", "stubB", "leaf"])
    rows = {r["id"]: r for r in page["rows"]}
    assert set(rows) == {"stubA"} and rows["stubA"]["isPlaceholder"] is True and rows["stubA"]["hasChildren"] is True      # stubB leads to a node the viewer may not read: not listed
    assert [r["id"] for r in (await browse(p, org, "stubA", ["fold", "stubA", "stubB", "leaf"], start_type="record"))["rows"]] == ["leaf"]
    assert (await flat_arrows(p, org, ["fold", "stubA", "stubB", "leaf"]))["fold"] is True      # in All Records too: the folder's only listed child is the stub


async def test_a_group_that_hides_its_children_lists_none(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=KIDS[:3])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "hid", "groupName": "Hider", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL", "hideChildren": True}], "recordGroups")
        await p.batch_create_edges([edge("hid", "recordGroups", "c0000", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
    await flip(pg_db, org)
    page = await browse(p, org, "hid", ["fold", *KIDS[:3]], start_type="recordGroup")
    assert page["rows"] == [] and page["total"] == 0


async def test_a_node_wider_than_the_bound_is_read_in_index_order_for_the_name_and_updated_sorts_and_refused_for_the_others(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(12)]
    await seed_folder(p, pg_db, org, 12, readable_kids=kids)
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    for field in ("name", "updatedAt"):
        for order in ("ASC", "DESC"):
            seen, after = [], None
            for _ in range(10):
                page = await browse(p, org, "fold", ["fold", *kids], limit=3, sort_field=field, sort_dir=order, after=after)
                seen += [r["id"] for r in page["rows"]]
                if not page["hasMore"]:
                    break
                last = page["rows"][-1]
                after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
            assert sorted(seen) == kids and len(seen) == len(set(seen)), (field, order)
    assert page["total"] == 12      # counted over the first children of the node, all of them here
    with pytest.raises(KnowledgeHubListingTooLarge):
        await browse(p, org, "fold", ["fold", *kids], sort_field="sizeInBytes")


async def test_a_wide_node_counts_its_children_exactly_when_kg_serves_the_connector_and_says_at_least_otherwise(pg_db, monkeypatch) -> None:
    exact_totals(monkeypatch)
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(12)]
    await seed_folder(p, pg_db, org, 12, readable_kids=kids[:9])
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    monkeypatch.setattr(kh_browse, "COUNT_SCAN", 4)
    served = await browse(p, org, "fold", ["fold", *kids[:9]], limit=3)
    assert served["total"] == 9 and served["counts"] == {"record": 9} and "totalCapped" not in served
    monkeypatch.setattr(kh_browse, "UNDECIDED_INLINE", -1)      # more undecided children than the count hands to the check: counted as when kg does not serve the connector
    assert (await browse(p, org, "fold", ["fold", *kids[:9]], limit=3))["totalCapped"] is True
    asked = await browse(p, org, "fold", ["fold", *kids[:9]], limit=3, exact_total=True)      # asked for the exact one: the check is asked about them all
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    walked = await browse(p, org, "fold", ["fold", *kids[:9]], limit=3)
    assert walked["total"] <= 4 and walked["totalCapped"] is True      # the listed ones among the first COUNT_SCAN children (in no order): a lower bound
    for page in (asked, await browse(p, org, "fold", ["fold", *kids[:9]], limit=3, exact_total=True)):
        assert page["total"] == 9 and page["counts"] == {"record": 9} and "totalCapped" not in page
    assert [r["id"] for r in served["rows"]] == [r["id"] for r in walked["rows"]] == kids[:3]


async def test_an_empty_page_of_a_wide_node_is_answered_when_its_count_takes_too_long(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(12)]
    await seed_folder(p, pg_db, org, 12, readable_kids=kids)
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)

    async def too_long(*_a, **_kw) -> None:
        raise kh_listing.TooLong
    monkeypatch.setattr(kh_browse.KhBrowseMixin, "_kh_browse_total", too_long)
    last = (await browse(p, org, "fold", ["fold", *kids]))["rows"][-1]
    page = await browse(p, org, "fold", ["fold", *kids], after={k: last[k] for k in ("nullRank", "sortKey", "id")})
    assert (page["rows"], page["total"], page["totalCapped"]) == ([], 0, True)


async def test_a_page_does_not_wait_for_the_check_of_more_undecided_children_than_a_sample_holds(pg_db, monkeypatch) -> None:
    """A bucket's folders that have no document of their own yet: the check of a thousand held the rows for over a second. Up to a sample's number (COUNT_SCAN) they are counted with the page, as ever;
    past it the page says at least, until it is asked for the exact total."""
    exact_totals(monkeypatch)
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(12)]
    await seed_folder(p, pg_db, org, 12, readable_kids=kids[:9])
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    real, theirs = kh_browse.class_sets, await _class_of(org, kids[0])

    async def unvouched(*a, **kw) -> object:
        got = await real(*a, **kw)
        return None if got is None else {**got, "unvouched": {*got["unvouched"], theirs}}
    monkeypatch.setattr(kh_browse, "class_sets", unvouched)
    for scan, asked, want in ((9, False, (9, False)), (8, False, (4, True)), (8, True, (9, False))):      # 4: the rows in hand, one past the page
        monkeypatch.setattr(kh_browse, "COUNT_SCAN", scan)
        page = await browse(p, org, "fold", ["fold", *kids[:9]], limit=3, exact_total=asked)
        assert (page["total"], bool(page.get("totalCapped"))) == want and [r["id"] for r in page["rows"]] == kids[:3], (scan, asked, page)
        assert page["counts"] == {"record": want[0]}, page


async def _group_with_a_folder(p, db, org: str) -> None:
    """A group ``top`` holding a folder ``f`` (granted) whose child ``k`` inherits from it, and a group ``side`` under ``top`` that ``k`` also belongs to (a second group: a link, no hierarchy edge)."""
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g.upper(), "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"} for g in ("top", "side")], "recordGroups")
        await p.batch_upsert_nodes([{"_key": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "recordName": i.upper(), **extra}
                                    for i, extra in (("f", {"mimeType": "application/vnd.folder"}), ("k", {}))], "records")
        await p.batch_create_edges([edge("top", "recordGroups", "f", "records", relationshipType="PARENT_CHILD"), edge("top", "recordGroups", "side", "recordGroups", relationshipType="PARENT_CHILD"),
                                    edge("f", "records", "k", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("k", "records", "f", "records")], "inheritPermissions")
        await p.batch_create_edges([edge("f", "records", "top", "recordGroups"), edge("k", "records", "top", "recordGroups"), edge("k", "records", "side", "recordGroups")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", "top", "recordGroups", type="USER", role="READER"), edge("u1", "users", "side", "recordGroups", type="USER", role="READER"),
                                    edge("u1", "users", "f", "records", type="USER", role="READER"), edge("u1", "users", "k", "records", type="USER", role="READER")], "permission")
    await flip(db, org)


@pytest.mark.parametrize(("how", "n"), [("capped", 4), ("too_long", 4), ("at_once", 9), ("asked", 9)])
async def test_a_wide_node_whose_count_reaches_the_cap_reports_counts_that_add_up_to_its_total(pg_db, monkeypatch, how, n) -> None:
    """The cap is where totals are capped (``CAP_TOTALS``), and where the page's rows would wait too long for the whole count."""
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(12)]
    await seed_folder(p, pg_db, org, 12, readable_kids=kids[:9])
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    monkeypatch.setattr(kh_browse, "COUNT_CAP", 4)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 4)
    exact_totals(monkeypatch, on=how != "capped")
    if how == "too_long":
        slow_counts(monkeypatch)
    page = await browse(p, org, "fold", ["fold", *kids[:9]], limit=3, exact_total=how == "asked")
    assert [r["id"] for r in page["rows"]] == kids[:3]
    assert page["total"] == n and bool(page.get("totalCapped")) is (n == 4) and page["counts"] == {"record": n}


async def test_an_arrow_counts_hierarchy_children_only_and_a_child_whose_class_kg_cannot_vouch_for_is_asked_of_the_check(pg_db) -> None:
    p, org = prov(pg_db), new_org()
    await _group_with_a_folder(p, pg_db, org)
    granted = ["top", "side", "f", "k"]
    rows = {r["id"]: r["hasChildren"] for r in (await browse(p, org, "top", granted, start_type="recordGroup"))["rows"]}
    assert rows == {"f": True, "side": False}      # k belongs to side but hangs under f: opening side lists nothing
    assert {i: a for i, a in (await flat_arrows(p, org, granted)).items() if i in ("f", "side")} == {"f": True, "side": False}
    assert (await browse(p, org, "side", granted, start_type="recordGroup"))["rows"] == []
    await _admin("UPDATE kg.records SET leaf = NULL WHERE org_id = $1 AND coll = 3 AND id = 'f'", org)      # k's class names f: kg can no longer vouch for it
    rows = {r["id"]: r["hasChildren"] for r in (await browse(p, org, "top", granted, start_type="recordGroup"))["rows"]}
    assert rows["f"] is True and [r["id"] for r in (await browse(p, org, "f", granted, start_type="record"))["rows"]] == ["k"]


def _statements(monkeypatch) -> list[tuple[str, tuple]]:
    """The tag and the arguments of every statement read from here on."""
    from app.core.db.uow import Tx
    seen: list[tuple[str, tuple]] = []
    for name in ("fetch", "fetchrow", "fetchval"):
        real = getattr(Tx, name)

        async def traced(self, sql, *args, real=real) -> object:
            m = re.search(r"pipeshub:([\w.]+)", sql)
            seen.append((m.group(1) if m else "", args))
            return await real(self, sql, *args)
        monkeypatch.setattr(Tx, name, traced)
    return seen


async def test_a_browse_decides_by_the_classes_of_the_rows_it_reads_not_by_every_class_of_the_connector(pg_db, monkeypatch) -> None:
    """A node held whole is decided by the classes of its children, of the start and its ancestors, and of its page's children (what their arrows read): the literals of the
    connector's other classes are not read. Here m, under k, inherits from k: browsing top reads f and k, and the class that names k is not decided; browsing f is, and lights k.
    h holds n, which nobody but n's own grant opens."""
    p, org = prov(pg_db), new_org()
    await _group_with_a_folder(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "m", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "recordName": "M"}], "records")
        await p.batch_create_edges([edge("k", "records", "m", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("m", "records", "k", "records")], "inheritPermissions")
        await p.batch_create_edges([edge("m", "records", "top", "recordGroups")], "belongsTo")
        await p.batch_upsert_nodes([{"_key": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "recordName": i.upper(), **extra}
                                    for i, extra in (("h", {"mimeType": "application/vnd.folder"}), ("n", {}))], "records")
        await p.batch_create_edges([edge("top", "recordGroups", "h", "records", relationshipType="PARENT_CHILD"), edge("h", "records", "n", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge(i, "records", "top", "recordGroups") for i in ("h", "n")], "belongsTo")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in ("m", "h", "n")], "permission")
    await flip(pg_db, org)
    granted = ["top", "side", "f", "k", "m"]
    from asyncpg import connect
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        k_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 3 AND id = 'k'", org)
        assert k_sk in {x for r in await con.fetch("SELECT clauses::text AS c FROM kg.scope_classes WHERE org_id = $1", org) for c in json.loads(r["c"]) for x in c}      # k is a literal
    finally:
        await con.close()
    seen = _statements(monkeypatch)
    assert {r["id"]: r["hasChildren"] for r in (await browse(p, org, "top", granted, start_type="recordGroup"))["rows"]} == {"f": True, "side": False}
    literals = {sk for tag, args in seen if tag == "kg.read_literals" for sk in args[1]}
    assert "kg.listing_classes" not in {t for t, _ in seen} and literals and k_sk not in literals, (literals, k_sk)
    assert {r["id"]: r["hasChildren"] for r in (await browse(p, org, "f", granted, start_type="record"))["rows"]} == {"k": True}
    assert [r["id"] for r in (await browse(p, org, "k", granted, start_type="record"))["rows"]] == ["m"]
    monkeypatch.setattr(kh_listing, "CLASS_COVER", 0)      # a row whose first child does not light it has more children than the page reads the classes of: every class of the connector decides them
    seen.clear()
    assert {r["id"]: r["hasChildren"] for r in (await browse(p, org, "top", granted, start_type="recordGroup"))["rows"]} == {"f": True, "side": False}
    assert not {"kg.listing_classes", "kg.browse_child_classes", "kg.listing_arrows"} & {t for t, _ in seen}      # f's first child lights it, and side has none: no other child is read
    assert {r["id"]: r["hasChildren"] for r in (await browse(p, org, "top", [*granted, "h"], start_type="recordGroup"))["rows"]} == {"f": True, "h": False, "side": False}
    assert "kg.listing_classes" in {t for t, _ in seen}


async def test_a_placeholders_walk_below_the_rows_a_browse_decides_by_class_asks_the_check(pg_db) -> None:
    """fold -> S1 (stub) -> S2 (stub) -> L, L inheriting from S2: the browse of fold decides by the classes of fold, S1 and S2 only, so L's class (which names S2) is the
    check's, which admits L when S2 is granted. S1 is listed (it leads to L) exactly then."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, {"_key": "S1", "recordName": "S1", "isPlaceholder": True}, {"_key": "S2", "recordName": "S2", "isPlaceholder": True}, {"_key": "L", "recordName": "Leaf"}]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([edge("fold", "records", "S1", "records", relationshipType="PARENT_CHILD"), edge("S1", "records", "S2", "records", relationshipType="PARENT_CHILD"),
                                    edge("S2", "records", "L", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("L", "records", "S2", "records")], "inheritPermissions")
        await p.batch_create_edges([edge(r["_key"], "records", "g1", "recordGroups") for r in recs], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in ("fold", "S1", "S2")], "permission")
    await flip(pg_db, org)
    assert {r["id"]: r["hasChildren"] for r in (await browse(p, org, "fold", ["fold", "S1", "S2"]))["rows"]} == {"S1": True}
    assert [r["id"] for r in (await browse(p, org, "S2", ["fold", "S1", "S2"], start_type="record"))["rows"]] == ["L"]
    assert (await browse(p, org, "fold", ["fold", "S1"]))["rows"] == []      # S2 not granted: neither it nor L is readable, and S1 leads nowhere


async def test_a_browse_reads_the_viewers_grants_in_the_connector_with_those_of_the_source_accounts_they_authenticated_as(pg_db) -> None:
    """Asked with the viewer's key and no grants, the browse reads the viewer's grants in the node's connector itself: a grant held by a source account the viewer authenticated as
    inside that connector counts, as in ``get_knowledge_hub_access_v3``."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=["c0001"])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "src", "orgId": org, "email": "src@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "src", "users", connectorId="app1", orgId=org)], "authenticatedAs")
        await p.batch_create_edges([edge("src", "users", "c0002", "records", type="USER", role="READER")], "permission")
    await flip(pg_db, org)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=None, user_key="u1", flatten=False,
                                                            start_id="fold", start_type="folder", include_scope=True)
        assert [r["id"] for r in page["rows"]] == ["c0001", "c0002"]
        assert "c0002" in (await p.get_knowledge_hub_access_v3("u1", org))["by_connector"]["app1"]      # the same grant the whole-access read gives


async def browse_app(p, org: str, app: str, granted: list[str], gated: list[str] | None = None, **kw) -> dict:
    with ctx(org):
        return await p.get_knowledge_hub_connector_page_v3(app_id=app, org_id=org, grantee_ids=["u1"], gated_app_ids=gated or [app], granted_ids=granted, limit=kw.pop("limit", 50),
                                                            flatten=False, start_id=app, start_type="app", include_scope=True, **kw)


async def test_a_browse_of_the_connector_lists_the_nodes_that_hang_from_it_the_viewer_may_open(pg_db, monkeypatch) -> None:
    """The App is the hierarchy parent of its top nodes in kg too, so it is browsed by its own key. A node whose parent is another connector's node does not hang from the App; it
    and a granted node with no hierarchy parent and no group are listed there only as chain-tops (granted, with no parent the viewer may open: the rule every store shares)."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=["c0001"])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app2", "name": "Other", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k.upper(), "connectorId": c, "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}
                                    for k, c in (("top2", "app2"), ("under", "app2"), ("loose", "app1"))], "records")
        await p.batch_create_edges([edge("app1", "apps", "fold", "records", relationshipType="PARENT_CHILD"), edge("app1", "apps", "g1", "recordGroups", relationshipType="PARENT_CHILD"),
                                    edge("app2", "apps", "top2", "records", relationshipType="PARENT_CHILD"), edge("fold", "records", "under", "records", relationshipType="PARENT_CHILD")],
                                   "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", "app2", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in ("top2", "under", "loose")], "permission")
    await flip(pg_db, org)
    granted = ["fold", "c0001", "loose"]
    page = await browse_app(p, org, "app1", granted)
    assert [(r["id"], r["hasChildren"], r["parentId"]) for r in page["rows"]] == [("fold", True, "app1"), ("loose", False, "app1")] and page["total"] == 2      # g1: not open to the viewer
    assert page["scope"]["admitted"] is True and page["scope"]["currentNode"]["id"] == "app1"
    # under hangs from app1's folder, which this browse (gated to app2 alone) may not open: a chain-top of app2
    assert [(r["id"], r["parentId"]) for r in (await browse_app(p, org, "app2", ["top2", "under"]))["rows"]] == [("top2", "app2"), ("under", "app2")]
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 1)      # more children than a browse holds: read by the children index in the name order
    assert [r["id"] for r in (await browse_app(p, org, "app1", granted))["rows"]] == ["fold", "loose"]
    with pytest.raises(KnowledgeHubListingTooLarge):
        await browse_app(p, org, "app1", granted, sort_field="sizeInBytes")
    with ctx(org):      # a connector the viewer is not gated to, and one of another organisation, are not browsed
        assert (await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app2"], granted_ids=granted, flatten=False,
                                                            start_id="app1", start_type="app", include_scope=True))["scope"]["admitted"] is False
    with ctx(new_org()):
        assert (await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=granted, flatten=False,
                                                            start_id="app1", start_type="app", include_scope=True))["rows"] == []



@pytest.mark.parametrize("wide", [False, True], ids=["held", "wide"])
async def test_a_browse_of_a_connector_this_process_distrusts_is_the_walks(pg_db, monkeypatch, wide) -> None:
    """Once the walk has disagreed with kg about a connector, a browse of it is the walk's (as ``read.decide``), whatever the mode still says: the children, the total and the arrows,
    for a node held in memory and one read in windows (``wide``)."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=[])
    with ctx(org):
        await p.batch_create_edges([edge("app1", "apps", "fold", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
    await flip(pg_db, org)
    await _open_to_all(org, "c0001")
    if wide:
        monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 1)
    page = await browse(p, org, "fold", ["fold"])
    assert [r["id"] for r in page["rows"]] == ["c0001"] and page["total"] == 1                                       # trusted: kg's answer, which differs from the graph
    assert [(r["id"], r["hasChildren"]) for r in (await browse_app(p, org, "app1", ["fold"]))["rows"]] == [("fold", True)]
    monkeypatch.setattr(net, "DISTRUSTED", {(org, "app1"): None})
    page = await browse(p, org, "fold", ["fold"])
    assert page["rows"] == [] and page["total"] == 0 and not page.get("totalCapped")
    assert [(r["id"], r["hasChildren"]) for r in (await browse_app(p, org, "app1", ["fold"]))["rows"]] == [("fold", False)]

async def test_a_filter_never_tells_a_node_the_viewer_may_not_open_from_one_that_does_not_exist(pg_db) -> None:
    """The connector and origin filters apply after the start is admitted: a node the viewer may not open is the same not-found as a missing one, whatever the filters."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 3, readable_kids=[])
    for start in ("c0001", "no-such-id"):
        for flt in (None, {"connector_ids": ["nope"]}, {"origins": ["COLLECTION"]}):
            assert (await browse(p, org, start, ["fold"], start_type="record", filters=flt))["scope"]["admitted"] is False, (start, flt)
    assert (await browse(p, org, "fold", ["fold"], filters={"connector_ids": ["nope"]}))["scope"]["admitted"] is True      # one they may open: admitted, and empty


async def test_the_breadcrumbs_name_no_connector_the_viewer_is_not_gated_to(pg_db) -> None:
    """A record of app2 under a folder of app1, for a viewer gated to app2 only: app1 is never named, the trail ends at app2."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 1, readable_kids=[])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app2", "name": "Other", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "under", "recordName": "UNDER", "connectorId": "app2", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("app1", "apps", "fold", "records", relationshipType="PARENT_CHILD"), edge("fold", "records", "under", "records", relationshipType="PARENT_CHILD")],
                                   "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", "app2", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", "under", "records", type="USER", role="READER")], "permission")
    await flip(pg_db, org)
    with ctx(org):
        page = await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=org, grantee_ids=["u1"], gated_app_ids=["app2"], granted_ids=["under"], flatten=False,
                                                            start_id="under", start_type="record", include_scope=True)
    assert [c["id"] for c in page["scope"]["breadcrumbs"]] == ["app2", "under"], page["scope"]


async def test_a_placeholder_that_leads_through_a_placeholder_listed_elsewhere_is_listed(pg_db) -> None:
    """fold -> S1 (stub) -> P (stub) -> L, and P also hangs from fold: S1 leads to L through P, so S1 is listed under fold exactly as opening it lists P."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, {"_key": "S1", "recordName": "S1", "isPlaceholder": True},
                {"_key": "P", "recordName": "P", "isPlaceholder": True}, {"_key": "L", "recordName": "Leaf"}]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([edge("fold", "records", "S1", "records", relationshipType="PARENT_CHILD"), edge("fold", "records", "P", "records", relationshipType="PARENT_CHILD"),
                                    edge("S1", "records", "P", "records", relationshipType="PARENT_CHILD"), edge("P", "records", "L", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge(r["_key"], "records", "g1", "recordGroups") for r in recs], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in ("fold", "S1", "P", "L")], "permission")
    await flip(pg_db, org)
    granted = ["fold", "S1", "P", "L"]
    under_fold = {r["id"]: r["hasChildren"] for r in (await browse(p, org, "fold", granted))["rows"]}
    assert under_fold == {"S1": True, "P": True}
    assert [r["id"] for r in (await browse(p, org, "S1", granted, start_type="record"))["rows"]] == ["P"]


async def test_a_node_of_a_connector_kg_has_not_copied_is_not_ready_and_one_not_gated_is_not_found(pg_db) -> None:
    """Not ready only for a start the viewer may open (r0000); one they may not (g1: u1 holds no grant on it, and nothing leads to it from the App) is the same not-found as a
    missing one, so the refusal says nothing of a node they cannot see."""
    from app.exceptions.graph_db_exceptions import KnowledgeHubListingNotReady

    from .test_kh_listing_flat import seed
    p, org = prov(pg_db), new_org()
    await seed(p, pg_db, org, 3, promote=False)
    with pytest.raises(KnowledgeHubListingNotReady):
        await browse(p, org, "r0000", ["r0000"], start_type="record")
    assert (await browse(p, org, "g1", ["r0000"], start_type="recordGroup"))["scope"]["admitted"] is False
    for start, typ in (("g1", "recordGroup"), ("r0000", "record")):
        with ctx(org):      # not gated to its connector, or no such node: not found
            assert (await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=org, grantee_ids=["u1"], gated_app_ids=["other"], granted_ids=["r0000"], flatten=False,
                                                                start_id=start, start_type=typ, include_scope=True))["scope"]["admitted"] is False
    assert (await browse(p, org, "no-such-id", ["r0000"], start_type="record"))["scope"]["admitted"] is False


async def test_children_the_classes_do_not_decide_are_asked_of_the_check_a_window_at_a_time(pg_db, monkeypatch) -> None:
    """Kg not serving the connector (or too many children it does not decide): a page asks the live check about the window it lists, not every child the node holds; the total is
    the readable ones among the first COUNT_SCAN, a lower bound."""
    from app.services.graph_db.postgres import access
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(300)]
    await seed_folder(p, pg_db, org, 300, readable_kids=kids)
    served = await browse(p, org, "fold", ["fold", *kids], limit=3)
    asked: list[str] = []
    real = access.accessible_rows

    async def counted(tx, org_id, ids, vrids, acc) -> list:
        asked.extend(ids)
        return await real(tx, org_id, ids, vrids, acc)
    monkeypatch.setattr(access, "accessible_rows", counted)
    monkeypatch.setattr(kh_browse, "COUNT_SCAN", 10)
    monkeypatch.setattr(kh_browse, "UNDECIDED_MAX", -1)      # served, but more undecided children than a read asks about at once
    monkeypatch.setattr(kh_browse, "UNDECIDED_INLINE", -1)
    mid = await browse(p, org, "fold", ["fold", *kids], limit=3)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    asked.clear()
    walked = await browse(p, org, "fold", ["fold", *kids], limit=3)
    assert [r["id"] for r in served["rows"]] == [r["id"] for r in mid["rows"]] == [r["id"] for r in walked["rows"]] == kids[:3]
    assert len(set(asked)) <= 120, len(set(asked))      # the window (100) and the counted ones (10), not the 300 children
    assert walked["total"] <= 10 and walked["totalCapped"] is True and mid["totalCapped"] is True


async def test_a_node_reads_its_linked_children_once_and_refuses_more_than_it_reads(pg_db, monkeypatch) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 4, readable_kids=KIDS[:4])
    with ctx(org):
        await p.batch_create_edges([edge("u1", "users", "g1", "recordGroups", type="USER", role="READER")], "permission")
    await flip(pg_db, org)
    # the folder's children also hang under g1 by a hierarchy link
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT r.org_id, g.sk, 1, r.sk FROM kg.records r JOIN kg.node_keys g ON g.org_id = r.org_id AND g.coll = 2 "
                 "AND g.id = 'g1' WHERE r.org_id = $1 AND r.id = ANY($2::text[])", org, KIDS[:3])
    granted = ["fold", "g1", *KIDS[:4]]
    first = await browse(p, org, "g1", granted, start_type="recordGroup")
    assert [r["id"] for r in first["rows"]] == [*KIDS[:3], "fold"], first["scope"]      # fold: a granted member of g1 with no hierarchy parent, a chain-top
    monkeypatch.setattr(kh_browse.kgl, "LINKS_MAX", 2)
    with pytest.raises(KnowledgeHubListingTooLarge):
        await browse(p, org, "g1", granted, start_type="recordGroup")
    assert (await browse(p, org, "g1", ["fold"], start_type="recordGroup"))["scope"]["admitted"] is False      # not open to the viewer: the 404, not the 422


async def test_a_node_counts_only_live_linked_children_against_its_bound_and_lists_one_behind_deleted_links(pg_db, monkeypatch) -> None:
    """The bound on a node's linked children counts the ones that are live and not hidden: links to deleted rows before a readable child neither refuse the browse nor hide the
    child, and the child's parent shows its arrow (exact when kg serves the connector, the sample when it does not)."""
    from .test_kh_listing_flat import _folder_with_a_linked_child_after
    p, org = prov(pg_db), new_org()
    await _folder_with_a_linked_child_after(p, pg_db, org, 300)
    monkeypatch.setattr(kh_browse.kgl, "LINKS_MAX", 250)
    for served in (True, False):
        if not served:
            await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
        assert [r["id"] for r in (await browse(p, org, "fold", ["fold", "far"]))["rows"]] == ["far"], served
        assert (await flat_arrows(p, org, ["fold", "far"]))["fold"] is True, served


# the statements checked for the plan of their values only (the page's snapshot plans each for its values): the windows of a wide node and its total
CUSTOM_ONLY = ("wide ", "children ", "undecided ", "count ", "once ")


# an index condition that names the node (or nodes) the statement asks about: a parent, a key, a child, an id (not merely the org, a kind or a class); ``>=`` is a seek's
NODE_COND = re.compile(r"\b(parent_sk|sk|child_sk|id|app_sk|group_sk)\b\)?(::text)?\s*>?=")




# after_first_load: the statistics are those the worker took when the connectors' first loads asked for them (kg.analyze_requests), and the org has grown tenfold since.
# Before the request, an org the statistics did not know was put at one row, and the plan of a page could read every kg row of the org (records_pkey bounded by
# the org alone, then a sort) instead of the parent's range of a children index: a near tie the planner broke either way.
@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
@pytest.mark.parametrize("analyzed", [False, True], ids=["after_first_load", "after_analyze"])
async def test_every_browse_statement_reads_by_an_index_and_never_scans_the_organisation(pg_db, kg_statistics_held, analyzed) -> None:
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 400, readable_kids=[])
    for _ in range(2):
        await seed_folder(p, pg_db, new_org(), 50, readable_kids=[])
    run_kg_analyze()                                    # each seed promoted its connector, which asked for the statistics
    # every child also hangs under a second parent (a hierarchy link), so a read of the links that is not by the parent walks all of them
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT r.org_id, g.sk, 1, r.sk FROM kg.records r JOIN kg.node_keys g ON g.org_id = r.org_id AND g.coll = 2 AND g.id = 'g1' "
                 "WHERE r.org_id = $1 AND r.parent_sk IS NOT NULL", org)
    # and most of the organisation's rows hang elsewhere (another node's children, some with no name or date), so a read of the organisation's range costs what it would
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, name_sort, updated_ms) SELECT $1, 60000000 + g, 3, 'other' || g, 3, a.sk, h.sk, "
                 "CASE WHEN g % 7 = 0 THEN NULL ELSE convert_to('other' || g, 'UTF8') END, CASE WHEN g % 5 = 0 THEN NULL ELSE g END FROM generate_series(1, 4000) g "
                 "JOIN kg.node_keys a ON a.org_id = $1 AND a.coll = 1 AND a.id = 'app1' JOIN kg.node_keys h ON h.org_id = $1 AND h.coll = 2 AND h.id = 'hid'", org)
    from asyncpg import connect
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        if analyzed:
            await con.execute("; ".join(f"ANALYZE {t}" for t in KG_TABLES))
        sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 3 AND id = 'fold'", org)
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        g1 = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 2 AND id = 'g1'", org)
        c1 = [await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 3 AND id = 'c0001'", org)]
        hide = app_sk      # the connector has a group that hides its children: each row's ancestors are read (``kgl.not_hidden``)
        statements = []
        # a node's children, the App's, and a node whose children are all linked; each with and without the filters and the hidden rows a request carries
        for start, key in (("node", sk), ("app", app_sk), ("linked", g1)):
            linked = [r["child_sk"] for r in await con.fetch(kgl.LINKED_CHILDREN, org, key, kgl.LINKS_MAX + 1, None)]
            for shaped, (flt, hid) in (("plain", ({}, None)), ("filtered", ({"search_query": "child", "updated_at": {"gte": 0}}, hide)), ("sidebar", ({"only_containers": True}, hide)),
                                         ("stamped sidebar", ({"only_containers": True}, hide))):
                def params(window: int, flt: dict = flt, hid: int | None = hid, key: int = key, linked: list = linked, stamped: bool = shaped.startswith("stamped")) -> tuple[kgl.Params, str, str | None]:
                    base, where = kh_listing.where_of(org, app_sk, {}, flt, hid, browse=True, stamped=stamped)
                    base.values[1], base.values[2] = key, window
                    return base, where, (base.add(linked) if linked else None)
                at = f"{start} {shaped}"
                for field in ("name", "updatedAt"):
                    for order in ("ASC", "DESC"):
                        for direction in ("next", "prev"):
                            for boundary in (None, {"nullRank": 0, "sortKey": "child 0100" if field == "name" else 1500, "id": "c0100"}):
                                pp, where, links = params(51)
                                branches = kgl.after(field, order, direction, boundary, pp) if boundary else None
                                statements.append((f"wide {at} {field} {order} {direction} {'after' if boundary else 'first'}",
                                                   kgl.page_sql(field, order, direction, where, branches, None, kgl.browse_scopes(links)), pp.values))
                ch, where, links = params(5001)
                held, _, _ = params(5001)
                und, _, und_links = params(201)
                cnt, _, cnt_links = params(10_001)
                statements += [(f"children {at}", kgl.children_sql(where, links), ch.values), (f"children_held {at}", kgl.children_held_sql(where, links), held.values),
                               (f"undecided {at}", kgl.browse_undecided_sql(where, und.add([3]), und.add(app_sk), und_links), und.values),
                               (f"count {at}", kgl.browse_count_sql(where, cnt.add([1]), cnt.add([2]), cnt.add(["x"]), cnt.add([3]), cnt.add(app_sk), cnt_links), cnt.values)]
                cnt, _, cnt_links = params(10_001)
                statements.append((f"count but some {at}", kgl.browse_count_sql(where, cnt.add([1]), cnt.add([2]), cnt.add(["x"]), cnt.add([3]), cnt.add(app_sk), cnt_links, left=cnt.add(c1)), cnt.values))
                probe, _, probe_links = params(201)
                kinds, _, kinds_links = params(10_001)
                statements += [(f"undecided probe {at}", kgl.browse_undecided_probe_sql(where, probe.add(app_sk), probe_links, probe.add([]) if probe_links else None), probe.values),
                               (f"count classes {at}", kgl.browse_classes_sql(where, kinds_links), kinds.values)]
                few, _, few_links = params(501)
                among, _, among_links = params(501)
                statements += [(f"children opened {at}", kgl.children_held_sql(where, few_links, f"r.class_id = ANY({few.add([1])}::bigint[]) OR r.app_sk IS DISTINCT FROM {few.add(app_sk)}::bigint"),
                                few.values), (f"children record among {at}", kgl.browse_record_among_sql(where, among_links), among.values)]
                if "sidebar" in shaped:
                    dense, _, _ = params(10_001, linked=None)
                    lit, _, lit_links = params(10_001)
                    by = (lit.add([1]), lit.add([2]), lit.add(["x"]), lit.add([3]), lit.add(app_sk), lit_links)
                    statements += [(f"children dense {at}", kgl.browse_dense_sql(where), dense.values),
                                   (f"count lit {at}", kgl.browse_lit_sql(where, *by, by_sk=False, left=lit.add(c1), stale=lit.add([]), most=lit.add(201)), lit.values)]
                for boundary in (None, {"nullRank": 0, "sortKey": "child 0100", "id": "c0100"}):
                    one, _, one_links = params(204)
                    branches = kgl.after("name", "ASC", "next", boundary, one) if boundary else None
                    sql = kgl.browse_once_sql("name", "ASC", "next", where, branches, one_links, (one.add([3]), one.add(app_sk), one.add(201)),
                                              (one.add([1]), one.add([2]), one.add(["x"]), one.add([3]), one.add(app_sk), one.add(10_001)))
                    statements.append((f"once {at} {'after' if boundary else 'first'}", sql, one.values))
        q = kgl.Params([org, [sk, g1], hide])
        admit = kgl.class_admit("c", q, {"plain": [1], "own": [2], "unvouched": [], "granted": ["x"], "walked": set()})
        arrows = kgl.arrows_sql(admit, kgl.undecided_child(q, [3], app_sk))      # as the listing asks it
        statements += [("children_of", kgl.children_of_sql(""), [org, [sk, g1], 200, hide]), ("children_of_bounded", kgl.children_of_sql(total=True), [org, [sk, g1], 1000, hide, 5000]),
                       ("held", kgl.HELD, [org, [g1], ["c0001", "fold"]]), ("chain_granted", kgl.CHAIN_GRANTED, [org, ["c0001", "fold"], "app1"]), ("chain_order", kgl.CHAIN_ORDER, [org, ["c0001", "fold"], "app1"]),
                       ("chain_rows", kgl.CHAIN_ROWS, [org, ["c0001", "fold"]]), ("chain_by_sk", kgl.CHAIN_BY_SK, [org, [sk, g1]]), ("app_key", kgl.APP_KEY, [org, "app1"]),
                       ("root_chain", grant_marks.ROOT_CHAIN, [org, [sk, *c1], app_sk]), ("keys_of", kgl.KEYS_OF, [org, [sk, *c1]]),
                       ("arrows", arrows, q.values), ("linked_children", kgl.LINKED_CHILDREN, [org, g1, 5001, hide]),
                       ("start", kgl.BROWSE_START, [org, "fold"]), ("start_connector", kh_browse.START_CONNECTOR, [org, "fold"]), ("up", kgl.BROWSE_UP, [org, [sk]]),
                       ("state", kgl.STATE, [org, "app1"]), ("hiders", kgl.HAS_HIDER, [org, app_sk]), ("hides", kgl.HIDES, [org, app_sk]), ("hidden of", kgl.HIDDEN_OF, [org, [sk, *c1], app_sk]), ("classes", kg_read.CLASSES_AT, [org, app_sk, 50_001]),
                       ("classes_of", kgl.CLASSES_OF, [org, app_sk, [1, 2, 3]]), ("child_classes", kgl.CHILD_CLASSES, [org, [sk, g1], 20_001, hide]),
                       ("links", kh_listing.LINKS, [org, [sk]]), ("keys", kh_listing.KEYS, [org, [sk]]), ("docs", kh_listing.DOCS, [org, ["records"], ["fold"]]),
                       ("files", kh_listing.FILES, [org, ["fold"]])]
        for name, sql, args in statements:
            await con.execute("SET enable_seqscan = off")
            # the probe as the page runs it (``kgl.PAGE_PROFILE``: no sort): the order it asks for is what ties it to the one index of that order
            await con.execute(f"SET enable_sort = {'off' if name.startswith('undecided probe') else 'on'}")
            # the plan for these values, and for the statements of a held node also the generic plan (a margin: a plan that does not depend on the values asked)
            plans = [("custom", json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + sql, *args)))]
            if not name.startswith(CUSTOM_ONLY):
                plans.append(("generic", await _generic_plan(con, sql)))
            for kind, plan in plans:
                at = f"{name} {kind} ({'after ANALYZE' if analyzed else 'after the first load'})"
                seq = [n["Relation Name"] for n in _nodes(plan) if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") in ("records", "links", "node_keys")]
                assert not seq, f"{at}: sequential scan of {seq}"
                # once analyzed, every read of the org's rows and links is bounded by the nodes it asks about, never a walk of the org's index (with no statistics the planner may
                # still pick a wider range of a small table: the plan without a scan above is what holds then)
                loose = plan_gate.unkeyed(plan, ("records", "links"), NODE_COND.pattern) if analyzed else []
                assert not loose, f"{at}: reads without the node in its index condition: {loose}"
                if name.startswith("wide"):      # the parent's children are read by an index on the parent (the children index, in its order, once the node is wide: the latency run's plans)
                    used = {n.get("Index Name") for n in _nodes(plan)}
                    assert any(str(u).startswith(("records_children_", "records_parent")) for u in used), f"{at}: {used}"
                if name.startswith("undecided probe"):      # another connector's children of the node by records_child_app, whose predicate the statement implies
                    assert "records_child_app" in {n.get("Index Name") for n in _nodes(plan)}, f"{at}: {[n.get('Index Name') for n in _nodes(plan)]}"
    finally:
        await con.close()


@pytest.mark.parametrize("mode", ["held", "by_window", "not_served", "wide"])
async def test_concurrent_browses_never_wait_for_a_second_pooled_connection(pg_db, monkeypatch, mode) -> None:
    """A browse reads everything on its page's one snapshot connection: the start, the children, the access checks, the arrows and the total (``by_window``: the children asked of
    the check a window at a time; ``not_served``: the walk; ``wide``: a node read in windows of the children index). With a pool of two and four browses at once, a browse that
    held one connection and waited for another would wait as long as the pool lets it: every connection would be held by a browse waiting the same way."""
    import dataclasses

    from app.core.db import DbConfig, KernelDB
    p0, org = prov(pg_db), new_org()
    await seed_folder(p0, pg_db, org, 8, readable_kids=KIDS[1:6])
    if mode == "not_served":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if mode == "by_window":
        monkeypatch.setattr(kh_listing, "CLASS_MAX", 0)
    if mode == "wide":
        monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    small = KernelDB(dataclasses.replace(DbConfig.from_env("connectors"), pool_max=2))
    await small.start()
    try:
        p = prov(small)
        pages = await asyncio.wait_for(asyncio.gather(*(browse(p, org, "fold", ["fold", *KIDS[1:6]]) for _ in range(4))), 30)
    finally:
        await small.close()
    for page in pages:
        assert [r["id"] for r in page["rows"]] == KIDS[1:6] and page["total"] == 5 and page["scope"]["admitted"] is True


async def test_a_browse_in_a_callers_transaction_asks_the_check_and_never_admits_by_class(pg_db, monkeypatch) -> None:
    """A caller's own transaction (read committed) is not one snapshot, so the classes it would read may be older than the rows: the browse asks the access check about every
    row, as the flat listing's page does, and lists the same children."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS[1:6])
    calls = []
    real = kh_listing.class_sets

    async def spy(*a, **kw) -> object:
        calls.append(True)
        return await real(*a, **kw)
    monkeypatch.setattr(kh_listing, "class_sets", spy)
    monkeypatch.setattr(kh_browse, "class_sets", spy)
    with ctx(org):
        tid = await p.begin_transaction([], [])
        try:
            page = await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["fold", *KIDS[1:6]], limit=50,
                                                               flatten=False, start_id="fold", start_type="folder", include_scope=True, transaction=tid)
        finally:
            await p.rollback_transaction(tid)
    assert not calls and [r["id"] for r in page["rows"]] == KIDS[1:6] and page["total"] == 5
    assert [r["id"] for r in (await browse(p, org, "fold", ["fold", *KIDS[1:6]]))["rows"]] == KIDS[1:6] and calls      # in the page's own snapshot the classes admit


@pytest.mark.parametrize("kid", ["k59", "k00"], ids=["last", "first"])
async def test_placeholder_walks_read_at_most_their_budget_and_list_the_same_placeholders_at_any_page_size(pg_db, monkeypatch, kid) -> None:
    """Twenty granted placeholders of 60 children each, the last of each granted: their first level alone is 1,200 rows. A request reads at most LEAD_NODES rows of it (cut in
    SQL), and a placeholder it does not reach is not dropped: the page ends before it, with a resume position. Each placeholder is decided by its own walk, so a browse paged
    at 3, 50 or 100 rows lists every placeholder, each once, in the same order. With the first of each granted, one child of each tells: a request reads those 20 rows and no more."""
    p, org = prov(pg_db), new_org()
    stubs = [f"s{i:02d}" for i in range(20)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, *({"_key": s, "recordName": f"Stub {s}", "isPlaceholder": True} for s in stubs),
                *({"_key": f"{s}k{j:02d}", "recordName": f"Kid {s} {j:02d}"} for s in stubs for j in range(60))]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([*(edge("fold", "records", s, "records", relationshipType="PARENT_CHILD") for s in stubs),
                                    *(edge(s, "records", f"{s}k{j:02d}", "records", relationshipType="PARENT_CHILD") for s in stubs for j in range(60))], "nodeRelations")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["fold", *stubs, *(f"{s}{kid}" for s in stubs)]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    monkeypatch.setattr(kh_listing, "LEAD_NODES", 100)
    requests: list[int] = []      # the placeholder-walk rows of each browse request (its page, its total and its arrows together)
    real_kq = kh_listing.KhListingMixin._kq

    async def kq(self, fn, transaction) -> object:
        got = await real_kq(self, fn, transaction)
        if requests and isinstance(got, list) and got and "parent" in got[0]:      # rows of a placeholder walk
            requests[-1] += len(got)
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kq", kq)

    async def request(**kw) -> dict:
        requests.append(0)
        return await browse(p, org, "fold", granted, **kw)
    pages: dict[int, list[str]] = {}
    for size in (3, 50, 100):
        seen, after = [], None
        for _ in range(60):
            page = await request(limit=size, after=after)
            seen += [r["id"] for r in page["rows"]]
            if not page["hasMore"]:
                break
            last = page["rows"][-1] if page["rows"] else None
            after = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        pages[size] = seen
    assert requests and max(requests) <= (100 if kid == "k59" else 0) + len(stubs), requests      # and one child of each, once
    assert pages[3] == pages[50] == pages[100] == stubs, pages


async def test_a_placeholder_walk_counts_the_groups_it_asks_about_chain_tops_against_its_budget(pg_db, monkeypatch) -> None:
    """A placeholder over 60 placeholder groups, each holding a granted record (so each is asked whether a chain-top is placed under it; none is: the record hangs from an open
    folder). With LEAD_NODES at 100 the walk reads the 60 groups and asks about 40 of them: rows read and groups asked together never pass the budget, and the placeholder,
    which leads nowhere within it, is not listed."""
    p, org = prov(pg_db), new_org()
    groups = [f"g{j:02d}" for j in range(60)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": f"Group {g}", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL",
                                     "isPlaceholder": True} for g in groups], "recordGroups")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, {"_key": "other", "recordName": "Other", "mimeType": "application/vnd.folder"},
                {"_key": "s", "recordName": "Stub", "isPlaceholder": True}, *({"_key": f"r{g}", "recordName": f"Rec {g}"} for g in groups)]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([edge("fold", "records", "s", "records", relationshipType="PARENT_CHILD"),
                                    *(edge("s", "records", g, "recordGroups", relationshipType="PARENT_CHILD") for g in groups),
                                    *(edge("other", "records", f"r{g}", "records", relationshipType="PARENT_CHILD") for g in groups)], "nodeRelations")
        await p.batch_create_edges([edge(f"r{g}", "records", g, "recordGroups") for g in groups], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["fold", "other", "s", *groups, *(f"r{g}" for g in groups)]
        await p.batch_create_edges([edge("u1", "users", i, "records" if not i.startswith("g") else "recordGroups", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    monkeypatch.setattr(kh_listing, "LEAD_NODES", 100)
    walks: list[int] = []
    asked: list[int] = []
    real_lead, real_tops = kh_listing.KhListingMixin._kh_lead, kh_listing.KhListingMixin._kh_tops_under

    async def lead(self, *a, **kw) -> tuple[bool, int]:
        found = await real_lead(self, *a, **kw)
        walks.append(found[1])
        return found

    def tops_under(self, *a, **kw) -> object:
        under = real_tops(self, *a, **kw)

        async def counted(groups: list) -> set[int]:
            asked.append(len(groups))
            return await under(groups)
        return counted if under else None
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_lead", lead)
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_tops_under", tops_under)
    page = await browse(p, org, "fold", granted)
    assert page["rows"] == [] and not page.get("resume"), page["rows"]
    assert walks and max(walks) <= 100 and sum(asked) == 40, (walks, asked)


async def test_a_browse_of_many_chain_top_holders_resolves_the_chain_tops_once(pg_db, monkeypatch) -> None:
    """A folder of 300 placeholder groups, each holding only a chain-top (a granted record that belongs to it and hangs from nothing). Every group is listed, with an arrow, and the
    request resolves the App's chain-top placements once: a fixed number of chain-top reads, not one per group."""
    p, org = prov(pg_db), new_org()
    groups = [f"g{j:03d}" for j in range(300)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": f"Group {g}", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL",
                                     "isPlaceholder": True} for g in groups], "recordGroups")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, *({"_key": f"r{g}", "recordName": f"Rec {g}"} for g in groups)]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([edge("fold", "records", g, "recordGroups", relationshipType="PARENT_CHILD") for g in groups], "nodeRelations")
        await p.batch_create_edges([edge(f"r{g}", "records", g, "recordGroups") for g in groups], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["fold", *groups, *(f"r{g}" for g in groups)]
        await p.batch_create_edges([edge("u1", "users", i, "recordGroups" if i.startswith("g") else "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    calls: dict[str, int] = {}
    for name in ("_kh_v3_chain_top_groups", "_kh_v3_chain_top_candidates", "_kh_v3_chain_top_hidden"):
        real = getattr(kh_browse.KhBrowseMixin, name)

        async def counted(self, *a, _real=real, _name=name, **kw) -> object:
            calls[_name] = calls.get(_name, 0) + 1
            return await _real(self, *a, **kw)
        monkeypatch.setattr(kh_browse.KhBrowseMixin, name, counted)
    # what this counts is reads, not time: the request's wall-clock budget (BUDGET_S) ends a page early and caps its total on a loaded host, as it should
    monkeypatch.setattr(kh_browse, "BUDGET_S", 3600.0)
    monkeypatch.setattr(kh_listing, "BUDGET_S", 3600.0)
    page = await browse(p, org, "fold", granted, limit=50)
    assert [r["id"] for r in page["rows"]] == groups[:50] and all(r["hasChildren"] for r in page["rows"]) and page["total"] == 300, page["rows"][:3]
    assert calls == {"_kh_v3_chain_top_groups": 1, "_kh_v3_chain_top_candidates": 1, "_kh_v3_chain_top_hidden": 1}, calls


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_a_wide_page_reads_each_linked_child_by_its_key_whatever_the_organisation_is_estimated_at(pg_db) -> None:
    """The page of a group whose 400 children are linked to it (``wide linked``): the linked children are read by their keys, one primary-key probe each, and the
    primary ones by the parent's range of a children index, however the planner estimates the organisation. Here the organisation is outside the most common values
    (statistics target 1 with a larger decoy org, as on a database of more organisations than the list holds) and estimated at the average of 2,000 one-row orgs.
    Read as ``r.sk = ANY(<the 400 keys>)``, the plan then read the organisation's whole range of another index (records_id on PostgreSQL 18, records_group on 17): the
    probes cost more than a range the planner put at a few rows, and with real statistics it flipped now and then."""
    from asyncpg import connect
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 400, readable_kids=[])
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT r.org_id, g.sk, 1, r.sk FROM kg.records r JOIN kg.node_keys g ON g.org_id = r.org_id AND g.coll = 2 AND g.id = 'g1' "
                 "WHERE r.org_id = $1 AND r.parent_sk IS NOT NULL", org)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, name_sort) SELECT $1, 60000000 + g, 3, 'other' || g, 3, a.sk, h.sk, convert_to('other' || g, 'UTF8') "
                 "FROM generate_series(1, 4000) g JOIN kg.node_keys a ON a.org_id = $1 AND a.coll = 1 AND a.id = 'app1' JOIN kg.node_keys h ON h.org_id = $1 AND h.coll = 2 AND h.id = 'hid'", org)
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("INSERT INTO kg.records (org_id, sk, coll, id, kind) SELECT left(md5('decoy' || $1), 24), g, 3, 'd' || g, 3 FROM generate_series(1, 6000) g", org)
        await con.execute("INSERT INTO kg.records (org_id, sk, coll, id, kind) SELECT left(md5('tiny' || $1 || g), 24), 1, 3, 'tiny', 3 FROM generate_series(1, 2000) g", org)
        await con.execute("ALTER TABLE kg.records ALTER COLUMN org_id SET STATISTICS 1")
        await con.execute("ANALYZE kg.records; ANALYZE kg.links; ANALYZE kg.node_keys")
        assert not await con.fetchval("SELECT most_common_vals::text::text[] @> ARRAY[$1] FROM pg_stats WHERE schemaname = 'kg' AND tablename = 'records' AND attname = 'org_id'", org)
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        g1 = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 2 AND id = 'g1'", org)
        linked = [r["child_sk"] for r in await con.fetch(kgl.LINKED_CHILDREN, org, g1, kgl.LINKS_MAX + 1, None)]
        assert len(linked) == 400
        for field in ("name", "updatedAt"):
            base, where = kh_listing.where_of(org, app_sk, {}, {}, None, browse=True)
            base.values[1], base.values[2] = g1, 51
            sql = kgl.page_sql(field, "ASC", "next", where, None, None, kgl.browse_scopes(base.add(linked)))
            plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *base.values))
            scans = plan_gate.scans(plan, "records")
            probes = [n for n in scans if plan_gate.keyed(n, r"\bsk = (?!ANY)", "records_pkey")]
            loose = [(n["Node Type"], plan_gate.bounds(n)) for n in scans if n not in probes and not plan_gate.keyed(n, r"parent_sk = ", r"records_(children_\w+|parent\w*)")]
            assert loose == [] and probes, (field, loose, plan)
            assert len(await con.fetch(sql, *base.values)) == 51
    finally:
        await con.execute("DELETE FROM kg.records WHERE org_id IN (SELECT left(md5('decoy' || $1), 24) UNION ALL SELECT left(md5('tiny' || $1 || g), 24) FROM generate_series(1, 2000) g)", org)
        await con.execute("ALTER TABLE kg.records ALTER COLUMN org_id SET STATISTICS -1")
        await con.execute("ANALYZE kg.records")             # the next tests plan with ordinary statistics
        await con.close()


@pytest.mark.pg_table_lock           # changes the planner statistics or storage settings of shared tables
async def test_the_chain_top_read_reads_each_graph_node_by_its_key_whatever_the_statistics(pg_db) -> None:
    """EXPLAIN gate for ``CHAIN_GRANTED`` (``_kh_v3_chain_top_groups``): an org of 4,000 records and 200 groups, 600 of them granted, read as the call reads it (custom plan) while the
    statistics know only two small orgs whose graph nodes share its partition, after ANALYZE, and with two more orgs of its size in that partition. In every state each graph node is
    read by its key for its kg row: an index scan of the partition's primary key with the id in its condition, one row per probe; kg.records and the connector's key are read once, never per
    row. As a join, the org's nodes were read whole once per granted row while the statistics did not know the org (they put it at one row), or once
    for the statement with a kg probe per node after ANALYZE (the access rule, an expression with no statistics, put it at 0.5 % of its nodes). Rows whose rule is not OPEN (RESTRICTED,
    an empty string) are left out; an absent or null rule is OPEN."""
    from asyncpg import connect
    p, org = prov(pg_db), new_org()
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        part = "satisfies_hash_partition('graph.nodes_def'::regclass, 16, (SELECT m FROM generate_series(0, 15) m WHERE satisfies_hash_partition('graph.nodes_def'::regclass, 16, m, $1::text)), $2::text)"
        same = [o for o in (new_org() for _ in range(400)) if await con.fetchval(f"SELECT {part}", org, o)][:4]
    finally:
        await con.close()
    assert len(same) == 4
    for o in same[:2]:
        await seed_folder(p, pg_db, o, 2, readable_kids=[])
    await _admin("ANALYZE kg.records; ANALYZE kg.node_keys; ANALYZE graph.nodes")
    await seed_folder(p, pg_db, org, 2, readable_kids=[])
    rules = ("CASE g % 10 WHEN 1 THEN '{\"accessRule\": \"RESTRICTED\"}' WHEN 2 THEN '{\"accessRule\": \"\"}' WHEN 3 THEN '{}' WHEN 4 THEN '{\"accessRule\": null}' "
             "ELSE '{\"accessRule\": \"OPEN\"}' END::jsonb")

    async def load(o: str) -> None:
        await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk) SELECT $1, 70000000 + g, CASE WHEN g <= 200 THEN 2 ELSE 3 END, 'chain' || g, "
                     "CASE WHEN g <= 200 THEN 2 ELSE 3 END, a.sk FROM generate_series(1, 4200) g JOIN kg.node_keys a ON a.org_id = $1 AND a.coll = 1 AND a.id = 'app1'", o)
        await _admin("INSERT INTO kg.node_keys (org_id, coll, id, sk) SELECT $1, CASE WHEN g <= 200 THEN 2 ELSE 3 END, 'chain' || g, 70000000 + g FROM generate_series(1, 4200) g", o)
        await _admin(f"INSERT INTO graph.nodes (org_id, coll, id, doc) SELECT $1, CASE WHEN g <= 200 THEN 'recordGroups' ELSE 'records' END, 'chain' || g, {rules} "
                     "FROM generate_series(1, 4200) g", o)
    await load(org)
    granted = [f"chain{g}" for g in range(1, 4201, 7)]
    expected = sorted(f"chain{g}" for g in range(1, 4201, 7) if g % 10 not in (1, 2))

    def unkeyed(plan: dict) -> list[str]:
        found = plan_gate.unkeyed(plan, "nodes", r"\bid = ", r"nodes\w*_pkey")
        found += [f"{n['Node Type']} on {n['Relation Name']}: {n['Actual Rows']} rows per probe" for n in plan_gate.scans(plan, "nodes") if n["Actual Rows"] > 1]
        # kg.records and the connector's key are read once, by whatever plan the statistics pick (a few thousand rows are a sequential scan even when analysed), never per row
        return found + [f"{n['Node Type']} on {n['Relation Name']} read {n['Actual Loops']} times" for n in plan_gate.scans(plan, ("records", "node_keys"))
                        if n.get("Actual Loops", 1) > 1]

    for state in ("fresh", "analysed", "crowded"):
        if state == "crowded":
            for o in same[2:]:
                await seed_folder(p, pg_db, o, 2, readable_kids=[])
                await load(o)
        if state != "fresh":
            await _admin("ANALYZE kg.records; ANALYZE kg.node_keys; ANALYZE graph.nodes")

        async def go(tx) -> tuple[object, list[str]]:
            ran = await tx.fetchval("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + kgl.CHAIN_GRANTED, org, granted, "app1")
            return (json.loads(ran) if isinstance(ran, str) else ran)[0], sorted(r["id"] for r in await tx.fetch(kgl.CHAIN_GRANTED, org, granted, "app1"))
        with ctx(org):
            plan, rows = await p._kq(go, None)
        assert rows == expected, (state, len(rows), len(expected))
        assert not (bad := unkeyed(plan)), f"{state}: {bad}"


async def test_a_request_reads_at_most_its_budget_over_all_its_placeholder_walks_and_resumes_at_one_it_cannot_finish(pg_db, monkeypatch) -> None:
    """Ten placeholders in one batch; the second leads only two levels down (30 placeholders, of which only the last has a child the viewer may open), and of the others' children the viewer may open the
    last alone (one child of each is read before any walk: LeadBudget.peeked). With LEAD_NODES at 100 a
    request reads at most 100 rows over every walk of its page, its total and its arrows together, the batches included; the deep placeholder it cannot finish is left undecided (the page resumes at it) and decided by the
    next request's own walk. Paged at 3, 50 or 100 rows, the browse lists all ten, each once, in order. Asked for the exact total, a request has the rows for all of them (EXACT_LEADS)."""
    exact_totals(monkeypatch)
    p, org = prov(pg_db), new_org()
    stubs = [f"s{i:02d}" for i in range(10)]
    deep = [f"p{j:02d}" for j in range(30)]
    width = {"s00": 5, **dict.fromkeys(stubs[2:], 10)}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, *({"_key": s, "recordName": f"Stub {s}", "isPlaceholder": True} for s in stubs),
                *({"_key": d, "recordName": f"Deep {d}", "isPlaceholder": True} for d in deep), *({"_key": f"{d}k", "recordName": f"Kid {d}"} for d in deep),
                *({"_key": f"{s}k{j:02d}", "recordName": f"Kid {s} {j:02d}"} for s, n in width.items() for j in range(n))]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([*(edge("fold", "records", s, "records", relationshipType="PARENT_CHILD") for s in stubs),
                                    *(edge("s01", "records", d, "records", relationshipType="PARENT_CHILD") for d in deep),
                                    *(edge(d, "records", f"{d}k", "records", relationshipType="PARENT_CHILD") for d in deep),
                                    *(edge(s, "records", f"{s}k{j:02d}", "records", relationshipType="PARENT_CHILD") for s, n in width.items() for j in range(n))], "nodeRelations")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["fold", *stubs, *deep, f"{deep[-1]}k", *(f"{s}k{n - 1:02d}" for s, n in width.items())]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    monkeypatch.setattr(kh_listing, "LEAD_NODES", 100)
    exact = await browse(p, org, "fold", granted, limit=50, exact_total=True)
    assert [r["id"] for r in exact["rows"]] == stubs and exact["total"] == 10 and "totalCapped" not in exact
    requests: list[int] = []      # the placeholder-walk rows of each browse request (its page, its total and its arrows together)
    real_kq = kh_listing.KhListingMixin._kq

    async def kq(self, fn, transaction) -> object:
        got = await real_kq(self, fn, transaction)
        if requests and isinstance(got, list) and got and "parent" in got[0]:      # rows of a placeholder walk
            requests[-1] += len(got)
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kq", kq)

    async def request(**kw) -> dict:
        requests.append(0)
        return await browse(p, org, "fold", granted, **kw)
    first = await request(limit=50)
    assert [r["id"] for r in first["rows"]] == ["s00"] and first.get("resume"), first["rows"]      # s01 waits for the next request
    assert first["totalCapped"] is True and first["total"] >= 1, first      # the total met placeholders the request's budget left undecided: at least, not exact
    pages: dict[int, list[str]] = {}
    for size in (3, 50, 100):
        seen, after = [], None
        for _ in range(40):
            page = await request(limit=size, after=after)
            seen += [r["id"] for r in page["rows"]]
            if not page["hasMore"]:
                break
            last = page["rows"][-1] if page["rows"] else None
            after = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        pages[size] = seen
    assert requests and max(requests) <= 100 + len(stubs), requests      # and one child of each, once
    assert pages[3] == pages[50] == pages[100] == stubs, pages


async def test_a_window_the_request_cannot_decide_at_all_resumes_before_it(pg_db, monkeypatch) -> None:
    """Asked a window at a time (kg does not serve the connector), the first window holds a placeholder whose walk spends the whole request's budget (100 children the viewer
    may not open) and the next window starts with a placeholder that leads somewhere: the request decides nothing of that window, so the page resumes where the first window
    ended, never past the second one, and the next page lists the placeholder."""
    p, org = prov(pg_db), new_org()
    plain = [f"a{i:03d}" for i in range(99)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        recs = [{"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"}, *({"_key": a, "recordName": a} for a in plain),
                {"_key": "a050s", "recordName": "a050s", "isPlaceholder": True}, *({"_key": f"w{j:03d}", "recordName": f"w{j:03d}"} for j in range(100)),
                {"_key": "b000", "recordName": "b000", "isPlaceholder": True}, {"_key": "leaf", "recordName": "leaf"}]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges([*(edge("fold", "records", a, "records", relationshipType="PARENT_CHILD") for a in [*plain, "a050s", "b000"]),
                                    *(edge("a050s", "records", f"w{j:03d}", "records", relationshipType="PARENT_CHILD") for j in range(100)),
                                    edge("b000", "records", "leaf", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["fold", "a050s", "b000", "leaf"]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)      # the rows are asked of the check a window at a time
    monkeypatch.setattr(kh_listing, "LEAD_NODES", 100)
    seen, after = [], None
    for _ in range(10):
        page = await browse(p, org, "fold", granted, limit=3, after=after)
        seen += [r["id"] for r in page["rows"]]
        if not page["hasMore"]:
            break
        last = page["rows"][-1] if page["rows"] else None
        after = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
    assert seen == ["b000"], seen


async def test_a_wide_nodes_total_counts_by_class_only_the_children_of_its_own_connector(pg_db, monkeypatch) -> None:
    """A child of another connector hangs under the folder and carries one of this connector's classes (a class is shared when its clauses hash the same). Read in windows,
    the folder's total counts by class only its own connector's children: the other connector's child goes to the access check, which does not admit it."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS[:8])
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app2", "name": "Other", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "alien", "recordName": "Alien", "connectorId": "app2", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("fold", "records", "alien", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
    await flip(pg_db, org)
    await _admin("UPDATE kg.records a SET class_id = c.class_id, r13 = c.r13, path = c.path FROM kg.records c WHERE a.org_id = $1 AND c.org_id = $1 AND a.id = 'alien' AND a.coll = 3 "
                 "AND c.id = 'c0000' AND c.coll = 3", org)
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 3)      # wide: the total is counted by class where the rows are
    page = await browse(p, org, "fold", ["fold", *KIDS[:8], "alien"])      # its id among the grants too: the class's own-grant arm would take it
    assert "alien" not in [r["id"] for r in page["rows"]] and page["total"] == 8, (page["total"], [r["id"] for r in page["rows"]])


async def test_a_wide_node_of_a_connector_with_more_classes_than_a_page_evaluates_is_counted_by_its_childrens_classes(pg_db, monkeypatch) -> None:
    """The connector holds more classes than a page evaluates (CLASS_MAX), its children fewer. A wide node is decided by the classes of the children it reads, as a node held
    whole is: its total is the count, not the lower bound of a sample (COUNT_SCAN), and the live walk is asked about none of its children."""
    import asyncpg

    from app.services.graph_db.postgres import access as access_sql
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS[1:6])
    with ctx(org):      # elsewhere in the connector, records of classes of their own
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR",
                                     **({"mimeType": "application/vnd.folder"} if k == "other" else {})} for k in ("other", "o1", "o2")], "records")
        await p.batch_create_edges([edge("other", "records", k, "records", relationshipType="PARENT_CHILD") for k in ("o1", "o2")], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in ("other", "o1")], "permission")
    await flip(pg_db, org)
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        every = await con.fetchval("SELECT count(*) FROM kg.scope_classes c JOIN kg.node_keys a ON a.org_id = c.org_id AND a.sk = c.app_sk WHERE c.org_id = $1 AND a.id = 'app1'", org)
        page = await con.fetchval("SELECT count(DISTINCT r.class_id) FROM kg.records r JOIN kg.records f ON f.org_id = r.org_id AND (f.sk = r.parent_sk OR f.sk = r.sk) "
                                  "WHERE r.org_id = $1 AND f.id = 'fold'", org)
    finally:
        await con.close()
    assert 0 < page < every, (page, every)      # the classes of the folder and its children
    monkeypatch.setattr(kh_listing, "CLASS_MAX", every - 1)      # every class of the connector is one too many; the children's are not
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 3)      # wide: read in windows of the children index
    monkeypatch.setattr(kh_browse, "COUNT_SCAN", 3)      # a total counted from a sample would stop short of the eight children
    walked: list[str] = []
    real = access_sql.accessible_rows

    async def spy(tx, org_, ids, *a, **kw) -> list:
        walked.extend(ids)
        return await real(tx, org_, ids, *a, **kw)
    monkeypatch.setattr(access_sql, "accessible_rows", spy)
    page = await browse(p, org, "fold", ["fold", *KIDS[1:6]])
    assert [r["id"] for r in page["rows"]] == KIDS[1:6] and page["total"] == 5 and not page.get("totalCapped"), (page["total"], page.get("totalCapped"))
    assert not set(walked) & set(KIDS), walked


def _record_prologues(monkeypatch, ran: list[tuple[object, str, tuple]]) -> None:
    """Record each unit's prologue (``KernelDB._prologue``: its role, plan cache mode, JIT and work_mem, run on the raw connection, not through ``Tx._run``) in ``ran``,
    first among its transaction's statements, so a replay plans each read with the settings the request planned it with."""
    import app.core.db.uow as uow
    real = uow.KernelDB._prologue

    class _Recorded:
        def __init__(self, con, tx) -> None:
            self._con, self._tx = con, tx

        async def fetchrow(self, sql, *args) -> object:
            ran.append((self._tx, sql, args))
            return await self._con.fetchrow(sql, *args)

    async def prologue(self, con, tx, *a, **kw) -> None:
        await real(self, _Recorded(con, tx), tx, *a, **kw)
    monkeypatch.setattr(uow.KernelDB, "_prologue", prologue)
    monkeypatch.setattr(uow, "read_begin_sql", lambda *_a, **_k: None)      # a prologue sent in one text with BEGIN cannot be replayed in a transaction: every unit sends its own


async def _children_rows_read(org: str, statements: list[tuple[object, str, tuple]]) -> dict[str, int]:
    """The kg.records rows each statement reads (scans and index scans of the table, from EXPLAIN ANALYZE: returned and removed by a filter), by its site. Each transaction
    of the request is replayed in one of its own, every statement in order (its prologue, settings and savepoints too: :func:`_record_prologues`), so a read is planned as it
    was: as the request's role, under the profile it ran with."""
    import asyncpg
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    read: dict[str, int] = {}
    try:
        for tx in dict.fromkeys(t for t, _, _ in statements):
            async with con.transaction():
                await con.execute("SELECT set_config('app.org_id', $1, true)", org)
                for t, sql, args in statements:
                    if t is not tx:
                        continue
                    body = sql.lstrip("/* ").split("*/", 1)[-1].lstrip().upper()
                    if "kg.records" not in sql or not body.startswith(("SELECT", "WITH")) or "SET_CONFIG(" in body[:200]:
                        await con.execute(sql, *args) if args else await con.execute(sql)
                        continue
                    plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args))
                    # the rows a scan examined: those it returned and those its filter (or a bitmap's recheck) rejected, so a scan that reads everything and keeps nothing counts
                    n = sum(int((x.get("Actual Rows", 0) + x.get("Rows Removed by Filter", 0) + x.get("Rows Removed by Index Recheck", 0)) * x.get("Actual Loops", 1))
                            for x in _nodes(plan) if x.get("Relation Name") == "records")
                    site = re.search(r"pipeshub:(\S+)", sql)
                    read[site.group(1) if site else sql[:40]] = read.get(site.group(1) if site else sql[:40], 0) + n
    finally:
        await con.close()
    return read


# The statements that read a node's children for its page, total and undecided rows: what this test holds to about a page whatever the width. (The start, its trail and
# the hidden rows are read by their keys; with no statistics for a new organisation the planner may read them otherwise, which the plan gate covers.)
CHILD_READS = {"kg.browse_once", "kg.browse_undecided_probe", "kg.browse_undecided", "kg.browse_count", "kg.listing_page", "kg.browse_children_held", "kg.browse_classes"}


async def test_a_wide_nodes_page_and_total_read_about_the_page_and_the_count_whatever_its_width(pg_db, monkeypatch) -> None:
    """A wide folder whose children kg decides, every one readable, of 300 and of 3,000 children. Its first page, its total (capped) and its undecided children (none) are read
    by the children indexes: about a page and the count's cap of rows, the same at either width, not every child of the folder (the one read of every child is for classes no
    index can find undecided: kgl.browse_once_sql)."""
    import app.core.db.uow as uow
    exact_totals(monkeypatch, on=False)
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    monkeypatch.setattr(kh_browse, "COUNT_CAP", 40)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 40)
    real = uow.Tx._run
    read: dict[int, dict[str, int]] = {}
    for width in (300, 3000):
        p, org = prov(pg_db), new_org()
        kids = [f"c{i:04d}" for i in range(width)]
        await seed_folder(p, pg_db, org, width, readable_kids=kids)
        ran: list[tuple[object, str, tuple]] = []

        async def spy(self, op, sql, *args, internal=False, ran=ran) -> object:
            ran.append((self, sql, args))      # the Tx itself: an id() of a finished one could be reused by the next
            return await real(self, op, sql, *args, internal=internal)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        _record_prologues(monkeypatch, ran)
        page = await browse(p, org, "fold", ["fold", *kids], limit=10)
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert [r["id"] for r in page["rows"]] == kids[:10] and page["total"] == 40 and page.get("totalCapped"), (width, page["total"], page.get("totalCapped"))
        assert all(any(x is t and q is uow.PROLOGUE_READ for x, q, _ in ran) for t in {id(t): t for t, _, _ in ran}.values()), "a unit replayed without its prologue"
        read[width] = await _children_rows_read(org, ran)
    small, large = (sum(v for k, v in read[w].items() if k in CHILD_READS) for w in (300, 3000))
    assert large < small + 50, read      # ten times the children, about the same reads


async def test_a_wide_nodes_child_of_a_class_its_sample_did_not_read_is_asked_of_the_check(pg_db, monkeypatch) -> None:
    """The classes of a wide node's children are read from a sample of them (``kgl.browse_classes_sql``, up to the count's cap): a child of a class the sample missed is
    undecided (``_browse_undecided``'s ``known``): left out of the count by class and asked of the access check, which admits it. Here the readable children's class is
    left out of what the sample found."""
    import asyncpg
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS[1:6])
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        missed = await con.fetchval("SELECT class_id FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'c0001'", org)
        every = await con.fetchval("SELECT count(*) FROM kg.scope_classes c JOIN kg.node_keys a ON a.org_id = c.org_id AND a.sk = c.app_sk WHERE c.org_id = $1 AND a.id = 'app1'", org)
    finally:
        await con.close()
    monkeypatch.setattr(kh_listing, "CLASS_MAX", every - 1)      # the connector's every class is too many: the browse reads its children's
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 3)
    real_sets = kh_browse.class_sets

    async def sampled(tx, org_, app_sk, held, only=None, *, app_id: str) -> object:
        return await real_sets(tx, org_, app_sk, held, None if only is None else [c for c in only if c != missed], app_id=app_id)
    monkeypatch.setattr(kh_browse, "class_sets", sampled)
    asked: list[str] = []
    real_check = type(p)._kh_v3_accessible_rows

    async def check(self, user_key, org_id, node_ids, *a, **kw) -> object:      # the access check the browse asks about rows its classes do not decide
        asked.extend(node_ids)
        return await real_check(self, user_key, org_id, node_ids, *a, **kw)
    monkeypatch.setattr(type(p), "_kh_v3_accessible_rows", check)
    page = await browse(p, org, "fold", ["fold", *KIDS[1:6]])
    assert [r["id"] for r in page["rows"]] == KIDS[1:6] and page["total"] == 5 and not page.get("totalCapped"), (page["total"], page.get("totalCapped"))
    assert set(KIDS[1:6]) <= set(asked), asked      # the children of the class the sample missed: the check's


async def test_an_arrow_samples_the_same_children_it_asks_about(pg_db, monkeypatch) -> None:
    """A folder of 250 children the classes decide (none readable) and one placeholder, first by name and written last, that leads to a readable record. The arrow's probe and
    its sample read the same first children (the children index's order), so the placeholder is in both and the folder's arrow is on, as opening it lists the placeholder."""
    p, org = prov(pg_db), new_org()
    kids = [f"z{i:03d}" for i in range(250)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        recs = [{"_key": "top", "recordName": "Top", "mimeType": "application/vnd.folder"}, {"_key": "fold", "recordName": "Folder", "mimeType": "application/vnd.folder"},
                *({"_key": k, "recordName": k} for k in kids)]
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_upsert_nodes([{"_key": "stub", "recordName": "aaa", "isPlaceholder": True, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"},
                                    {"_key": "leaf", "recordName": "leaf", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("top", "records", "fold", "records", relationshipType="PARENT_CHILD"),
                                    *(edge("fold", "records", k, "records", relationshipType="PARENT_CHILD") for k in kids),
                                    edge("fold", "records", "stub", "records", relationshipType="PARENT_CHILD"), edge("stub", "records", "leaf", "records", relationshipType="PARENT_CHILD")],
                                   "nodeRelations")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["top", "fold", "stub", "leaf"]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    assert [r["id"] for r in (await browse(p, org, "fold", granted))["rows"]] == ["stub"]
    assert {r["id"]: r["hasChildren"] for r in (await browse(p, org, "top", granted))["rows"]} == {"fold": True}


@pytest.mark.parametrize("mode", ["served", "walk", "wide", "wide_walk"])
async def test_the_sidebar_lists_the_groups_and_folders_a_browse_lists_and_a_record_exactly_where_its_arrow_is_on(pg_db, monkeypatch, mode) -> None:
    """A group of records and folders, all open to the viewer: ``handbook`` and ``twin`` share a readable child (one by its primary parent, the other by a link), ``locked``'s
    only child is not readable, ``leaf`` has none, the folder ``empty`` has none and ``fold`` has one. The sidebar (``only_containers``) is the browse's rows that are groups or
    folders, and its records whose arrow is on: every page, its total and its counts, whether kg serves the connector or not, held or read in windows."""
    p, org = prov(pg_db), new_org()
    folder = {"mimeType": "application/vnd.folder"}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "space", "groupName": "Space", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        recs = [("handbook", {}), ("twin", {}), ("locked", {}), ("leaf", {}), ("empty", folder), ("fold", folder), ("page", {}), ("secret", {}), ("inner", {})]
        await p.batch_upsert_nodes([{"_key": i, "recordName": i.title(), "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", **extra} for i, extra in recs],
                                   "records")
        await p.batch_create_edges([*(edge("space", "recordGroups", i, "records", relationshipType="PARENT_CHILD") for i in ("handbook", "twin", "locked", "leaf", "empty", "fold")),
                                    edge("handbook", "records", "page", "records", relationshipType="PARENT_CHILD"), edge("twin", "records", "page", "records", relationshipType="PARENT_CHILD"),
                                    edge("locked", "records", "secret", "records", relationshipType="PARENT_CHILD"), edge("fold", "records", "inner", "records", relationshipType="PARENT_CHILD")],
                                   "nodeRelations")
        await p.batch_create_edges([edge(i, "records", "space", "recordGroups") for i, _ in recs], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["space", *(i for i, _ in recs if i != "secret")]
        await p.batch_create_edges([edge("u1", "users", "space", "recordGroups", type="USER", role="READER"),
                                    *(edge("u1", "users", i, "records", type="USER", role="READER") for i in granted[1:])], "permission")
    await flip(pg_db, org)
    if mode.endswith("walk"):
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    if mode.startswith("wide"):
        monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 2)
    full = await browse(p, org, "space", granted, start_type="recordGroup")
    assert {r["id"]: r["hasChildren"] for r in full["rows"]} == {"handbook": True, "twin": True, "locked": False, "leaf": False, "empty": False, "fold": True}
    want = [r["id"] for r in full["rows"] if r["nodeType"] != "record" or r["hasChildren"]]
    seen, after = [], None
    for _ in range(10):
        page = await browse(p, org, "space", granted, start_type="recordGroup", limit=2, after=after, filters={"only_containers": True})
        assert page["total"] == len(want) and page["counts"] == {"record": 2, "folder": 2}, (page["total"], page["counts"])
        seen += [r["id"] for r in page["rows"]]
        if not page["hasMore"]:
            break
        last = page["rows"][-1]
        after = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
    assert seen == want == ["empty", "fold", "handbook", "twin"], seen


@pytest.mark.parametrize("mode", ["served", "walk"])
async def test_a_sidebar_record_whose_placeholder_the_budget_leaves_undecided_is_listed_on_a_later_page(pg_db, monkeypatch, mode) -> None:
    """Two records of a folder each lead through a chain of placeholders to a readable record; the request's budget of placeholder walks ends with the first chain, so the second
    record's arrow is undecided. The sidebar ends the page before it, with a resume position and a capped total, and lists it on the next page: every row once."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        chains = {r: [f"{r}-s{i}" for i in range(3)] for r in ("a1", "b1")}
        recs = [("fold", {"mimeType": "application/vnd.folder"}), ("a1", {}), ("b1", {}), ("c1", {}), ("zfold", {"mimeType": "application/vnd.folder"}),
                *((s, {"isPlaceholder": True}) for c in chains.values() for s in c), ("a1-leaf", {}), ("b1-leaf", {})]
        await p.batch_upsert_nodes([{"_key": i, "recordName": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", **extra} for i, extra in recs],
                                   "records")
        hops = [*(("fold", i) for i in ("a1", "b1", "c1", "zfold")), *((r, c[0]) for r, c in chains.items()), *((c[i], c[i + 1]) for c in chains.values() for i in range(2)),
                *((c[-1], f"{r}-leaf") for r, c in chains.items())]
        await p.batch_create_edges([edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in hops], "nodeRelations")
        await p.batch_create_edges([edge(i, "records", "g1", "recordGroups") for i, _ in recs], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = [i for i, _ in recs]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    if mode == "walk":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    monkeypatch.setattr(kh_listing, "LEAD_NODES", 3)      # one chain's walk (three rows) spends the request's budget
    seen, capped, after = [], [], None
    for _ in range(10):
        page = await browse(p, org, "fold", granted, after=after, filters={"only_containers": True})
        seen += [r["id"] for r in page["rows"]]
        capped.append(bool(page.get("totalCapped")))
        if not page["hasMore"]:
            break
        last = page["rows"][-1] if page["rows"] else None
        after = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
    assert seen == ["a1", "b1", "zfold"], seen
    assert capped[0] is True, capped


@pytest.mark.parametrize("mode", ["served", "walk"])
async def test_a_sidebar_head_record_with_many_deep_placeholders_reads_at_most_twice_the_budget_and_is_listed(pg_db, monkeypatch, mode) -> None:
    """The first record of a folder holds 30 placeholders, each a chain of ten that leads nowhere: deciding its arrow would read 300 rows. A request reads at most twice
    LEAD_NODES rows of placeholder walks (its own budget, and one for the first row it looks at) and one child of each of the 30, then lists the record with its arrow off and the total capped: the viewer
    may open it. Every page moves on, and every row is listed once, at any page size."""
    p, org = prov(pg_db), new_org()
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        chains = [[f"h-s{i:02d}-{j}" for j in range(10)] for i in range(30)]
        recs = [("fold", {"mimeType": "application/vnd.folder"}), ("h", {}), ("m", {"mimeType": "application/vnd.folder"}), ("z", {}), ("z-kid", {}),
                *((s, {"isPlaceholder": True}) for c in chains for s in c)]
        await p.batch_upsert_nodes([{"_key": i, "recordName": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", **extra} for i, extra in recs],
                                   "records")
        hops = [*(("fold", i) for i in ("h", "m", "z")), ("z", "z-kid"), *(("h", c[0]) for c in chains), *((c[j], c[j + 1]) for c in chains for j in range(9))]
        await p.batch_create_edges([edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in hops], "nodeRelations")
        await p.batch_create_edges([edge(i, "records", "g1", "recordGroups") for i, _ in recs], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = [i for i, _ in recs]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    if mode == "walk":
        await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)
    monkeypatch.setattr(kh_listing, "LEAD_NODES", 20)
    requests: list[int] = []      # the placeholder-walk rows of each request
    real_kq = kh_listing.KhListingMixin._kq

    async def kq(self, fn, transaction) -> object:
        got = await real_kq(self, fn, transaction)
        if requests and isinstance(got, list) and got and "parent" in got[0]:
            requests[-1] += len(got)
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kq", kq)
    for size in (1, 2, 50):
        seen, after, first = [], None, None
        for _ in range(10):
            requests.append(0)
            page = await browse(p, org, "fold", granted, limit=size, after=after, filters={"only_containers": True})
            first = first or page
            seen += [r["id"] for r in page["rows"]]
            if not page["hasMore"]:
                break
            last = page["rows"][-1] if page["rows"] else None
            nxt = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
            assert nxt != after, (size, seen)      # the page moved on
            after = nxt
        assert seen == ["h", "m", "z"], (size, seen)
        assert first["totalCapped"] is True and {r["id"]: r["hasChildren"] for r in first["rows"]}.get("h") is False, first
    assert max(requests) <= 2 * 20 + 30, requests


async def test_a_sidebar_samples_about_as_many_records_children_as_it_lists_and_pages_through_every_record_once(pg_db, monkeypatch) -> None:
    """A folder held whole with 5,000 records the classes admit, each holding a child the classes cannot decide (a pending restamp), so every record's arrow samples its
    children and asks the live check. A sidebar page of one samples the children of about that many records, not of all 5,000; a total is read within the request's sampling
    bound and capped past it; and paging through lists every record once, each page moving on."""
    p, org = prov(pg_db), new_org()
    recs = [f"r{i:04d}" for i in range(5000)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        await p.batch_upsert_nodes([{"_key": i, "recordName": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", **extra}
                                    for i, extra in [("fold", {"mimeType": "application/vnd.folder"}), ("kid", {}), *((r, {}) for r in recs)]], "records")
        await p.batch_create_edges([*(edge("fold", "records", r, "records", relationshipType="PARENT_CHILD") for r in recs),
                                    *(edge(r, "records", "kid", "records", relationshipType="PARENT_CHILD") for r in recs)], "nodeRelations")
        await p.batch_create_edges([edge(i, "records", "g1", "recordGroups") for i in ["fold", "kid", *recs]], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["fold", "kid", *recs]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    await _admin("UPDATE kg.records SET r13 = true WHERE org_id = $1 AND coll = 3 AND id = 'kid'", org)      # the classes no longer decide it: the live check does
    sampled: list[int] = []
    real = kh_listing.KhListingMixin._kh_arrows_read

    async def counted(self, *a, **kw) -> object:
        got = await real(self, *a, **kw)
        sampled[-1] += len(got[1])
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_arrows_read", counted)

    async def request(**kw) -> dict:
        sampled.append(0)
        return await browse(p, org, "fold", granted, filters={"only_containers": True}, **kw)
    page = await request(limit=1, include_total=False)
    assert [r["id"] for r in page["rows"]] == ["r0000"] and page["hasMore"] and sampled[-1] <= 10, sampled
    monkeypatch.setattr(kh_browse, "SIDEBAR_SCAN_MAX", 300)
    page = await request(limit=1)
    assert page["totalCapped"] is True and 0 < page["total"] < 5000 and sampled[-1] <= 300 + 10, (page["total"], sampled)
    seen, after = [], None
    for _ in range(100):
        page = await request(limit=500, after=after, include_total=False)
        seen += [r["id"] for r in page["rows"]]
        assert sampled[-1] <= 300 + 501, sampled
        if not page["hasMore"]:
            break
        last = page["rows"][-1]
        nxt = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        assert nxt != after
        after = nxt
    assert seen == recs, (len(seen), len(set(seen)))


async def test_a_sidebar_page_reads_each_records_children_once_and_within_the_requests_bound(pg_db, monkeypatch) -> None:
    """Ten records of a folder, each with 200 children the classes do not decide (a pending restamp). A sidebar page samples them to decide the records' arrows, and the
    rows it returns reuse those arrows: no record's children are read twice, and the request reads no more than its bound (plus the first row's own sample)."""
    p, org = prov(pg_db), new_org()
    recs = [f"r{i}" for i in range(10)]
    kids = {r: [f"{r}-k{j:03d}" for j in range(200)] for r in recs}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "g1", "groupName": "G", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}], "recordGroups")
        nodes = ["fold", *recs, *(k for ks in kids.values() for k in ks)]
        await p.batch_upsert_nodes([{"_key": i, "recordName": i, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR",
                                     **({"mimeType": "application/vnd.folder"} if i == "fold" else {})} for i in nodes], "records")
        await p.batch_create_edges([*(edge("fold", "records", r, "records", relationshipType="PARENT_CHILD") for r in recs),
                                    *(edge(r, "records", k, "records", relationshipType="PARENT_CHILD") for r, ks in kids.items() for k in ks)], "nodeRelations")
        await p.batch_create_edges([edge(i, "records", "g1", "recordGroups") for i in nodes], "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in nodes], "permission")
    await flip(pg_db, org)
    await _admin("UPDATE kg.records SET r13 = true WHERE org_id = $1 AND coll = 3 AND id LIKE 'r%-k%'", org)      # the live check decides the children
    monkeypatch.setattr(kh_browse, "SIDEBAR_SCAN_MAX", 1000)
    reads: dict[int, int] = {}
    real = kh_listing.KhListingMixin._kh_arrows_read

    async def counted(self, *a, **kw) -> object:
        got = await real(self, *a, **kw)
        for k in got[1]:
            reads[k["parent"]] = reads.get(k["parent"], 0) + 1
        return got
    monkeypatch.setattr(kh_listing.KhListingMixin, "_kh_arrows_read", counted)
    page = await browse(p, org, "fold", nodes, filters={"only_containers": True}, include_total=False)
    listed = [r["id"] for r in page["rows"]]
    assert listed and listed == recs[:len(listed)] and all(r["hasChildren"] for r in page["rows"]) and page["hasMore"], listed
    assert max(reads.values()) <= 200 and sum(reads.values()) <= 1000 + 200, reads


async def test_a_wide_folder_with_more_undecided_children_than_the_classes_count_keeps_the_bounded_paths(pg_db, monkeypatch) -> None:
    """A folder too wide to hold whose undecided children (here: copied without their stamp, as mid-sync) are more than the classes count: its page and total are the walk's
    (the total of a sample, capped), and the one read of the children stops at the undecided ones the limit takes: no count and no window of the whole folder."""
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    monkeypatch.setattr(kh_browse, "UNDECIDED_MAX", 3)
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(30)]
    await seed_folder(p, pg_db, org, 30, readable_kids=kids)
    await _admin("UPDATE kg.records SET path = NULL WHERE org_id = $1 AND id = ANY($2::text[])", org, kids[:20])      # 20 undecided: the fourth is within any 14 read

    def shown(page: dict) -> tuple:
        return [(r["id"], r["hasChildren"]) for r in page["rows"]], page.get("total"), page.get("totalCapped"), page.get("nRecord"), page.get("nFolder")
    got = shown(await browse(p, org, "fold", ["fold", *kids], start_type="record", limit=4))
    monkeypatch.setenv("PG_KG_READ", "0")
    assert shown(await browse(p, org, "fold", ["fold", *kids], start_type="record", limit=4)) == got
    monkeypatch.delenv("PG_KG_READ")
    assert got[1] is not None and len(got[0]) == 4

    from asyncpg import connect
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 3 AND id = 'fold'", org)
        app_sk = await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = 1 AND id = 'app1'", org)
        base, where = kh_listing.where_of(org, app_sk, {}, {}, None, browse=True)
        base.values[1], base.values[2] = sk, 20
        sql = kgl.browse_once_sql("name", "ASC", "next", where, None, None, (base.add([]), base.add(app_sk), base.add(4)),
                                  (base.add([]), base.add([]), base.add([]), base.add([]), base.add(app_sk), base.add(10_001)))
        await con.execute("SELECT set_config('app.org_id', $1, false)", org)
        plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *base.values))
        assert len((await con.fetch(sql, *base.values))[0]["undecided"]) == 4
    finally:
        await con.close()
    # the children the CTE's own read produced (its body: what was read of the folder, before any scan of it filters), and every scan of it with the rows its filter removed:
    # all stop by the fourth undecided child (at most 14 read, whatever the order), not at the folder's 30
    body = [n for n in _nodes(plan) if n.get("Subplan Name") == "CTE r"]
    assert len(body) == 1 and body[0].get("Actual Rows", 0) * max(1, body[0].get("Actual Loops", 1)) <= 14, body
    read = [n for n in _nodes(plan) if n.get("Node Type") == "CTE Scan"]
    assert read and max((n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * max(1, n.get("Actual Loops", 1)) for n in read) <= 14, read


async def _page_rows_read(org: str, statements: list[tuple[object, str, tuple]], sites: tuple[str, ...] = ("kg.listing_page", "kg.listing_page_admitted")) -> list[int]:
    """The kg.records rows each read of ``sites`` (by default the page's windows, kg.listing_page) examined, from EXPLAIN ANALYZE: each replayed after its unit's prologue
    (:func:`_record_prologues`: the request's role, plan cache mode, JIT and work_mem) and the settings its transaction set before it."""
    import asyncpg
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    read: list[int] = []
    try:
        for tx in dict.fromkeys(t for t, _, _ in statements):
            async with con.transaction():
                await con.execute("SELECT set_config('app.org_id', $1, true)", org)
                for t, sql, args in statements:
                    if t is not tx:
                        continue
                    if "set_config(" in sql:      # the prologue, a profile or its restore; a savepoint's profile comes with its SAVEPOINT, in one string
                        await (con.fetch(sql, *args) if args else con.execute(sql))
                    elif (site := re.search(r"pipeshub:(\S+)", sql[:80])) and site.group(1) in sites:
                        plan = json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *args))
                        assert "JIT" not in plan[0], sql[:80]      # a sort the profile leaves (of the window) is not compiled
                        read.append(sum(int((x.get("Actual Rows", 0) + x.get("Rows Removed by Filter", 0)) * x.get("Actual Loops", 1))
                                        for x in _nodes(plan) if x.get("Relation Name") == "records"))
    finally:
        await con.close()
    return read


@pytest.mark.pg_table_lock      # analyses kg.records
@pytest.mark.parametrize(("field", "way"), [("name", "ASC"), ("name", "DESC"), ("updatedAt", "DESC"), ("updatedAt", "ASC")])
async def test_a_wide_nodes_page_reads_a_window_of_its_children_once_the_table_is_analysed(pg_db, monkeypatch, field: str, way: str) -> None:
    """A wide folder of 300 and of 3,000 children, every one readable, browsed by each order the children indexes serve after kg.records is analysed (autovacuum does, once the
    sync has written enough). Each window read of the page reads about its window (100 rows) by the children index of the order, not every child of the folder and a sort:
    the statistics put a new organisation's folder at a row or two, so without its profile the planner took the narrowest index and sorted what it read."""
    import app.core.db.uow as uow
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    real = uow.Tx._run
    for width in (300, 3000):
        p, org = prov(pg_db), new_org()
        kids = [f"c{i:04d}" for i in range(width)]
        await seed_folder(p, pg_db, org, width, readable_kids=kids)
        await _admin("ANALYZE kg.records")
        ran: list[tuple[object, str, tuple]] = []

        async def spy(self, op, sql, *args, internal=False, ran=ran) -> object:
            ran.append((self, sql, args))
            return await real(self, op, sql, *args, internal=internal)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        _record_prologues(monkeypatch, ran)
        page = await browse(p, org, "fold", ["fold", *kids], limit=10, sort_field=field, sort_dir=way, include_total=False)      # a page with no total: windows only
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert len(page["rows"]) == 10, page["rows"]
        assert all(any(x is t and q is uow.PROLOGUE_READ for x, q, _ in ran) for t in {id(t): t for t, _, _ in ran}.values()), "a unit replayed without its prologue"
        read = await _page_rows_read(org, ran, ("kg.listing_page", "kg.browse_children_held"))      # the held check (is it wide?) too
        assert read and all(n <= 150 for n in read), (width, read)


@pytest.mark.parametrize("alien", [False, True], ids=["own", "with_another_connectors_child"])
async def test_a_folder_past_the_hold_lists_and_counts_what_it_does_held_whole(pg_db, monkeypatch, alien: bool) -> None:
    """A folder of twelve files, a stub that leads to a readable file and one that leads nowhere, a file linked from another folder (and one of another connector): past BROWSE_HOLD it is read
    from the children index, and lists, orders, pages and counts what it does held whole. Its children are decided by every class of the connector when this process keeps them, else
    (kg was written since) by their own, and the connector's others are not read. In an order no children index holds, or filtered, it is held."""
    import app.core.db.uow as uow
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(12)]
    await seed_folder(p, pg_db, org, 12, readable_kids=kids[1:10])
    file = {"connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app2", "name": "Other", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": "stub", "recordName": "c0004 stub", "isPlaceholder": True, **file}, {"_key": "blind", "recordName": "c0005 stub", "isPlaceholder": True, **file},
                                    {"_key": "leaf", "recordName": "leaf", **file}, {"_key": "linked", "recordName": "c0006 linked", **file}, {"_key": "nope", "recordName": "nope", **file}], "records")
        await p.batch_upsert_nodes([{"_key": "home", "recordName": "Home", "mimeType": "application/vnd.folder", **file}, {"_key": "alien", "recordName": "Alien", **file, "connectorId": "app2"}], "records")
        await p.batch_create_edges([edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in (
            ("home", "linked"), ("fold", "linked"), ("fold", "stub"), ("fold", "blind"), ("fold" if alien else "home", "alien"), ("stub", "leaf"), ("blind", "nope"), ("c0002", "leaf"))], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in ("stub", "blind", "leaf", "linked")], "permission")
    await flip(pg_db, org)
    granted = ["fold", *kids[1:10], "stub", "blind", "leaf", "linked"]
    sites: list[str] = []
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        if at := re.search(r"pipeshub:(\S+)", sql[:80]):
            sites.append(at.group(1))
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", spy)

    async def pages(field: str, way: str, **kw) -> list:
        out, after = [], None
        for _ in range(9):
            page = await browse(p, org, "fold", granted, limit=4, sort_field=field, sort_dir=way, after=after, **kw)
            out.append(([(r["id"], r["hasChildren"]) for r in page["rows"]], page["total"], page["counts"], page.get("totalCapped"), page["hasMore"]))
            if not page["hasMore"]:
                return out
            last = page["rows"][-1]
            after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        raise AssertionError(out)
    orders = [(f, w) for f in ("name", "updatedAt") for w in ("ASC", "DESC")]
    held = {o: await pages(*o) for o in orders}
    assert sorted(r for rows, *_ in held["name", "ASC"] for r, _ in rows) == sorted([*kids[1:10], "stub", "linked"]) and "kg.browse_classes" not in sites, held
    assert held["name", "ASC"][0][1] == 11 and ("c0002", True) in held["name", "ASC"][0][0], held
    monkeypatch.setattr(kh_browse, "BROWSE_HOLD", 5)
    for kept in (False, True):
        monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        if kept:
            with ctx(org):
                assert await p.kh_warm_classes() == 2
        sites.clear()
        assert {o: await pages(*o) for o in orders} == held, kept
        assert ("kg.browse_classes" in sites, "kg.listing_classes" in sites) == (not kept, False), (kept, sites)
        assert ("kg.browse_undecided_probe" in sites) == (kept or not alien), (kept, sites)      # a class of its children the connector does not hold: each child is read
    monkeypatch.setattr(kh_browse, "BROWSE_HOLD", 13)      # past it with every child, not with the nine files the viewer may open and the four no class decides: held with those alone
    for kept in (False, True):
        monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
        if kept:
            with ctx(org):
                assert await p.kh_warm_classes() == 2
        sites.clear()
        assert {o: await pages(*o) for o in orders} == held, kept
        assert not {"kg.listing_page", "kg.browse_count", "kg.browse_undecided_probe", "kg.browse_undecided", "kg.browse_once"} & set(sites), (kept, sites)
    monkeypatch.setattr(kh_browse, "BROWSE_HOLD", 2)      # more in the sidebar than the hold, and a record among the children: held, for the records' arrows
    sites.clear()
    assert [r for rows, *_ in await pages("name", "ASC", filters={"only_containers": True}) for r, _ in rows] == ["stub", "c0002"] and "kg.browse_record_among" in sites, sites
    sites.clear()
    assert [r for rows, *_ in await pages("createdAt", "ASC") for r, _ in rows] and await pages("name", "ASC", filters={"search_query": "c000"})
    assert not {"kg.browse_undecided_probe", "kg.browse_classes"} & set(sites), sites


@pytest.mark.parametrize("case", ["dense", "sparse", "waiting"])
async def test_the_sidebar_of_a_wide_project_lists_and_counts_what_it_does_held_whole(pg_db, monkeypatch, case: str) -> None:
    """A project of twenty tickets with a file the viewer may open, and one each whose only child is a file they may not, a linked file, a placeholder that leads to a readable file, one that leads
    nowhere, another connector's file, a file the classes do not decide, one that only its ticket opens; a ticket they may not open, a linked one, a folder, and tickets with nothing below.
    Past the hold its sidebar is read in windows, and its records are counted by the classes of their children: the rows, their order, the pages, the total and the counts are those of the
    project held whole. So too with a class kg cannot vouch for, in a connector with a group that hides its children, and beside changes that wait to be copied (``waiting``, with no other
    connector's file). With many tickets that hold nothing (``sparse``) it is held: a window would pass them all."""
    import app.core.db.uow as uow
    from app.services.graph_db.postgres.kg.drainer import drain_org
    p, org, sparse = prov(pg_db), new_org(), case == "sparse"
    for part in (kh_browse, kh_listing):      # a slow statement must not end the count early
        monkeypatch.setattr(part, "BUDGET_S", 60)
    file, folder = {"connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}, {"mimeType": "application/vnd.folder"}
    kid = {**{f"t{i:02d}": f"t{i:02d}-kid" for i in range(20)}, "t50": "shut", "t51": "by-link", "t52": "stub", "t53": "blind", "t54": "alien", "t55": "pending", "t56": "t56-kid", "t57": "t57-kid",
           "t58": "t58-kid"}
    bare = [f"u{i:03d}" for i in range(200 if sparse else 4)]
    more = {"fold": folder, "home": folder, "sub": folder, "leaf": {}, "nope": {}, "stub": {"isPlaceholder": True}, "blind": {"isPlaceholder": True}, "alien": {} if case == "waiting" else {"connectorId": "app2"}}
    nodes = {k: more.get(k, {}) for k in (*more, *kid, *kid.values(), *bare)}
    hops = [("home", "by-link"), ("home", "t57"), *(("fold", k) for k in (*bare, "sub", *kid)), *kid.items(), ("stub", "leaf"), ("blind", "nope")]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": a, "name": a, "type": "DRIVE", "orgId": org} for a in ("app1", "app2")], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": g, "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"} for g in ("g1", "hid")], "recordGroups")
        await p.batch_upsert_nodes([{"_key": k, "recordName": k, **file, **extra} for k, extra in nodes.items()], "records")
        await p.batch_create_edges([edge(a, "records", b, "records", relationshipType="PARENT_CHILD") for a, b in hops], "nodeRelations")
        await p.batch_create_edges([edge(k, "records", "g1", "recordGroups") for k in nodes if k != "alien"], "belongsTo")
        await p.batch_create_edges([edge("t58-kid", "records", "t58", "records")], "inheritPermissions")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", a, "apps") for a in ("app1", "app2")], "userAppRelation")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in nodes if k not in ("shut", "nope", "t56", "t58-kid")], "permission")
        gate = await p.get_knowledge_hub_access_context_v2(user_key="u1", org_id=org)
    await flip(pg_db, org)
    await _admin("UPDATE kg.records SET r13 = true WHERE org_id = $1 AND coll = 3 AND id = 'pending'", org)      # the live check decides it
    sites: list[str] = []
    real, real_sets = uow.Tx._run, kh_browse.class_sets

    async def spy(self, op, sql, *args, internal=False) -> object:
        if at := re.search(r"pipeshub:(\S+)", sql[:80]):
            sites.append(at.group(1))
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", spy)

    async def pages(field: str, way: str) -> list:
        out, after = [], None
        for _ in range(20):
            with ctx(org):
                page = await p.get_knowledge_hub_connector_page_v3(app_id="", org_id=org, grantee_ids=gate["grantee_ids"], gated_app_ids=gate["gated_app_ids"], granted_ids=None, user_key="u1",
                                                                    flatten=False, start_id="fold", start_type="folder", include_scope=True, limit=4, sort_field=field, sort_dir=way, after=after,
                                                                    filters={"only_containers": True})
            out.append(([(r["id"], r["hasChildren"]) for r in page["rows"]], page["total"], page["counts"], page.get("totalCapped"), page["hasMore"]))
            if not page["hasMore"]:
                return out
            last = page["rows"][-1]
            after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        raise AssertionError(out)
    orders = [(f, w) for f in ("name", "updatedAt") for w in ("ASC", "DESC")]

    async def same(want: list[str], *, by_class: bool = not sparse) -> None:
        """Every page of the sidebar in every order, held whole and past the hold: ``want``, by name."""
        monkeypatch.setattr(kh_browse, "BROWSE_HOLD", 500)
        sites.clear()
        held = {o: await pages(*o) for o in orders}
        by_name = held["name", "ASC"]
        assert [r for rows, *_ in by_name for r, _ in rows] == want and by_name[0][1:4] == (len(want), {"record": len(want) - 1, "folder": 1}, None), by_name
        assert "kg.browse_lit" not in sites
        monkeypatch.setattr(kh_browse, "BROWSE_HOLD", 5)
        for kept in (False, True):      # the classes of the children alone are read first, and every class of the connector is kept
            monkeypatch.setattr(kg_read, "CLASSES_KEPT", kg_read._classes_kept())
            if kept:
                with ctx(org):
                    await p.kh_warm_classes()
            sites.clear()
            assert {o: await pages(*o) for o in orders} == held, kept
            assert ("kg.browse_dense" in sites, "kg.listing_page" in sites, "kg.browse_lit" in sites) == (True, not sparse, by_class), sorted(set(sites))
    want = ["sub", *(f"t{i:02d}" for i in range(20)), "t51", "t52", "t54", "t55", "t57", "t58"]
    if case == "waiting":
        with ctx(org):      # a grant taken away and one given: the copy still has the old ones
            await p.batch_delete_edges([edge("u1", "users", "t03-kid", "records")], "permission")
            await p.batch_create_edges([edge("u1", "users", "shut", "records", type="USER", role="READER")], "permission")
        await same(sorted({*want, "t50"} - {"t03"}))
        return
    await same(want)
    with monkeypatch.context() as m:
        m.setattr(kh_browse, "UNDECIDED_MAX", 2)      # more of them than are asked about: the total is what is known
        page = (await pages("name", "ASC"))[0]
        assert (page[3], page[1] < len(want)) == ((None, False) if sparse else (True, True)), page
        m.setattr(kh_browse, "UNDECIDED_MAX", 200)
        for most in range(1, len(want)):      # the records looked at may all open on nothing: a total below the cap is still no whole one
            m.setattr(kh_browse, "COUNT_CAP", most)
            page = (await pages("name", "ASC"))[0]
            assert page[3] or page[1] == len(want), (most, page)

    only = await _class_of(org, "t58-kid")
    assert only not in {await _class_of(org, k) for k in ("t58", "t00-kid")}

    async def unvouched(*a, **kw) -> object:
        got = await real_sets(*a, **kw)
        return None if got is None else {**got, "unvouched": {*got["unvouched"], only}}
    with monkeypatch.context() as m:
        m.setattr(kh_browse, "class_sets", unvouched)
        m.setattr(kh_listing, "class_sets", unvouched)
        await same(want)

    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "hid", "groupName": "hid", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL", "hideChildren": True}], "recordGroups")
        await p.batch_create_edges([edge("t04-kid", "records", "hid", "recordGroups")], "belongsTo")
    await drain_org(pg_db, org)
    await same([k for k in want if k != "t04"], by_class=False)


async def _class_of(org: str, key: str) -> int:
    from asyncpg import connect
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        return await con.fetchval("SELECT class_id FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = $2", org, key)
    finally:
        await con.close()


def _table_rows(plan: list) -> int:
    """The rows of kg.records a plan that ran read from the table itself, not from an index alone."""
    return sum(n.get("Heap Fetches", 0) if n["Node Type"] == "Index Only Scan" else (n.get("Actual Rows", 0) + n.get("Rows Removed by Filter", 0)) * n.get("Actual Loops", 1)
               for n in _nodes(plan) if n.get("Relation Name") == "records")


@pytest.mark.pg_table_lock      # vacuums and analyses kg.records
async def test_a_wide_nodes_children_are_counted_and_its_sidebar_found_with_no_read_of_the_table_for_the_rest(pg_db) -> None:
    """A folder of 300 files, one of which was given a file below it after the copy: whether a browse can hold them, which of them its sidebar lists and how many the viewer's classes open
    is read in records_children_updated_class. As rows of the table each file was a random block: most of a second for the first browse of a folder of 10,000, more for its sidebar."""
    import asyncpg

    from app.services.graph_db.postgres.kg.drainer import drain_org
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(300)]
    await seed_folder(p, pg_db, org, 300, readable_kids=kids)
    assert not (await browse(p, org, "fold", ["fold", *kids], filters={"only_containers": True}))["rows"]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "deep", "recordName": "Deep", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"}], "records")
        await p.batch_create_edges([edge("c0007", "records", "deep", "records", relationshipType="PARENT_CHILD")], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", "deep", "records", type="USER", role="READER")], "permission")
    await drain_org(pg_db, org)
    assert [r["id"] for r in (await browse(p, org, "fold", ["fold", *kids, "deep"], filters={"only_containers": True}))["rows"]] == ["c0007"]
    await _vacuum_all_visible(("kg.records",))
    await _admin("ANALYZE kg.records")
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:
        sk, app_sk = [await con.fetchval("SELECT sk FROM kg.node_keys WHERE org_id = $1 AND coll = $2 AND id = $3", org, c, i) for c, i in ((3, "fold"), (1, "app1"))]
        classes = [r[0] for r in await con.fetch("SELECT DISTINCT class_id FROM kg.records WHERE org_id = $1 AND parent_sk = $2 AND class_id IS NOT NULL", org, sk)]
        async with con.transaction():
            await con.execute("SELECT set_config('app.org_id', $1, true)", org)
            await con.fetchrow(kgl.PAGE_PROFILE)
            for filters, n, ids in (({}, 101, []), ({"only_containers": True}, 1, ["c0007"])):
                base, where = kh_listing.where_of(org, app_sk, {}, filters, None, browse=True, stamped=True)
                base.values[1], base.values[2] = sk, 101
                sql = kgl.children_held_sql(where, None)
                rows = await con.fetch(sql, *base.values)
                assert (rows[0]["n"], [r["id"] for r in rows if r["id"]]) == (n, ids)
                # (a few rows more: those of a page that another session has written to since the vacuum)
                assert _table_rows(json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *base.values))) < len(ids) + 20, filters
            # of the folder's 300 files those of no class but one: none is read, nor any row for the rest
            q = kgl.Params([org, sk, 101])
            sql = kgl.children_held_sql("", None, f"r.class_id = ANY({q.add([-1])}::bigint[]) OR r.app_sk IS DISTINCT FROM {q.add(app_sk)}::bigint")
            assert [(r["n"], r["id"]) for r in await con.fetch(sql, *q.values)] == [(0, None)]
            assert _table_rows(json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *q.values))) < 20
            q = kgl.Params([org, sk, 10_001])
            sql = kgl.browse_count_sql("", q.add(classes), q.add([]), q.add([]), q.add([]), q.add(app_sk), None, by_sk=True, left=q.add([]))
            assert [tuple(r) for r in await con.fetch(sql, *q.values)] == [(3, False, 300)]
            assert _table_rows(json.loads(await con.fetchval("EXPLAIN (ANALYZE, FORMAT JSON) " + sql, *q.values))) < 20
    finally:
        await con.close()


@pytest.mark.pg_table_lock      # analyses kg.records
@pytest.mark.parametrize(("field", "way"), [("name", "ASC"), ("name", "DESC"), ("updatedAt", "DESC"), ("createdAt", "ASC"), ("sizeInBytes", "DESC")])
async def test_a_connectors_flat_listing_reads_a_window_per_page_once_the_table_is_analysed(pg_db, monkeypatch, field: str, way: str) -> None:
    """The flat listing of a connector of 300 and of 3,000 records, after kg.records is analysed: each window read of the page reads about its window by the connector's index
    of the order, in every order the listing serves, not every record of the connector and a sort."""
    import app.core.db.uow as uow
    real = uow.Tx._run
    for width in (300, 3000):
        p, org = prov(pg_db), new_org()
        kids = [f"c{i:04d}" for i in range(width)]
        await seed_folder(p, pg_db, org, width, readable_kids=kids)
        await _admin("ANALYZE kg.records")
        ran: list[tuple[object, str, tuple]] = []

        async def spy(self, op, sql, *args, internal=False, ran=ran) -> object:
            ran.append((self, sql, args))
            return await real(self, op, sql, *args, internal=internal)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        _record_prologues(monkeypatch, ran)
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["fold", *kids], limit=10,
                                                                sort_field=field, sort_dir=way, include_total=False)
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert len(page["rows"]) == 10, page["rows"]
        assert all(any(x is t and q is uow.PROLOGUE_READ for x, q, _ in ran) for t in {id(t): t for t, _, _ in ran}.values()), "a unit replayed without its prologue"
        read = await _page_rows_read(org, ran)
        assert read and all(n <= 150 for n in read), (width, read)


@pytest.mark.pg_table_lock      # analyses kg.records
async def test_a_flat_listing_of_a_small_scope_in_a_large_connector_reads_its_keys_not_the_connector(pg_db, monkeypatch) -> None:
    """The flat listing below a folder of 5 records, in a connector of 3,000, after kg.records is analysed: the scope's rows are read by their keys (``r.sk = ANY(scope)``),
    about the 5 of them, not the connector in the order's index (the profile that turns sorts off for an unscoped window would make that the plan); so are the rows no class
    decides (kg.listing_undecided: here the class of the connector's other 3,000 rows is one kg cannot vouch for) and the page's total (kg.listing_count): as a filter on
    the connector's rows (by the class's index, records_list_class), a scope read every row of the class. The page asks the connector for its undecided rows once, up to the number
    past which the folder's stored path alone does not tell what lies below it."""
    import app.core.db.uow as uow
    p, org = prov(pg_db), new_org()
    kids = [f"c{i:04d}" for i in range(3000)]
    await seed_folder(p, pg_db, org, 3000, readable_kids=kids)
    small = [f"s{i}" for i in range(5)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "small", "recordName": "Small", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR", "mimeType": "application/vnd.folder"},
                                    *({"_key": k, "recordName": f"Small {k}", "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for k in small)], "records")
        await p.batch_create_edges([edge("small", "records", k, "records", relationshipType="PARENT_CHILD") for k in small], "nodeRelations")
        await p.batch_create_edges([edge("u1", "users", k, "records", type="USER", role="READER") for k in ["small", *small]], "permission")
    await flip(pg_db, org)
    await _admin("ANALYZE kg.records")
    import asyncpg
    con = await asyncpg.connect(os.environ["PG_ADMIN_URL"])
    try:      # the class of the connector's 3,000 other rows, made one kg cannot vouch for: its rows are undecided, those of the scope none
        shared = await con.fetchval("SELECT class_id FROM kg.records WHERE org_id = $1 AND coll = 3 AND id = 'c0000'", org)
        assert shared is not None
    finally:
        await con.close()
    real_sets = kh_listing.class_sets

    async def unvouched(*a, **kw) -> object:
        got = await real_sets(*a, **kw)
        return None if got is None else {**got, "unvouched": {*got["unvouched"], shared}}
    monkeypatch.setattr(kh_listing, "class_sets", unvouched)
    real = uow.Tx._run
    for field, way in (("name", "ASC"), ("updatedAt", "DESC"), ("sizeInBytes", "DESC")):
        ran: list[tuple[object, str, tuple]] = []

        async def spy(self, op, sql, *args, internal=False, ran=ran) -> object:
            ran.append((self, sql, args))
            return await real(self, op, sql, *args, internal=internal)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        _record_prologues(monkeypatch, ran)
        with ctx(org):
            page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["small", *small], limit=10,
                                                                start_id="small", start_type="folder", sort_field=field, sort_dir=way)
            # a page past a cursor counts its total (kg.listing_count): the first page's windows reach the end of the scope, and count it themselves
            at = page["rows"][1]
            later = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=["small", *small], limit=2,
                                                                 start_id="small", start_type="folder", sort_field=field, sort_dir=way,
                                                                 after={"nullRank": at["nullRank"], "sortKey": at["sortKey"], "id": at["id"]})
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert sorted(r["id"] for r in page["rows"]) == small, page["rows"]
        assert [r["id"] for r in later["rows"]] == [r["id"] for r in page["rows"][2:4]] and later["total"] == 5, (later["rows"], later["total"])
        assert any("pipeshub:kg.listing_count" in q[:60] for _, q, _ in ran), "the scoped total was not counted"
        assert all(any(x is t and q is uow.PROLOGUE_READ for x, q, _ in ran) for t in {id(t): t for t, _, _ in ran}.values()), "a unit replayed without its prologue"
        read = await _page_rows_read(org, ran, ("kg.listing_page", "kg.listing_page_admitted", "kg.listing_undecided", "kg.listing_count"))
        assert [n for n in read if n > 20] == [kh_listing.UNDECIDED_MAX + 1] * 2 and len(read) > 4, (field, way, read)      # once for each of the two pages


# The reads of a wide node's children for its first page: its window, its undecided children and its count (and whether it is wide at all).
FIRST_PAGE_READS = ("kg.browse_once", "kg.browse_undecided_probe", "kg.browse_undecided", "kg.browse_count", "kg.listing_page", "kg.browse_children_held", "kg.browse_classes")


@pytest.mark.pg_table_lock      # analyses kg.records
async def test_a_wide_nodes_first_page_reads_its_window_and_the_counts_cap_once_the_table_is_analysed(pg_db, monkeypatch) -> None:
    """The page a folder opens on (no cursor, with its total), for a wide folder of 300 and of 3,000 children, every one readable, after kg.records is analysed: its children
    are read about as far as its window (100 rows) and the count's cap (40 here), the same at either width, not every child of the folder."""
    import app.core.db.uow as uow
    exact_totals(monkeypatch, on=False)
    monkeypatch.setattr(kh_browse, "BROWSE_MEMORY_MAX", 5)
    monkeypatch.setattr(kh_browse, "COUNT_CAP", 40)
    monkeypatch.setattr(kh_listing, "COUNT_CAP", 40)
    real = uow.Tx._run
    read: dict[int, int] = {}
    for width in (300, 3000):
        p, org = prov(pg_db), new_org()
        kids = [f"c{i:04d}" for i in range(width)]
        await seed_folder(p, pg_db, org, width, readable_kids=kids)
        await _admin("ANALYZE kg.records")
        ran: list[tuple[object, str, tuple]] = []

        async def spy(self, op, sql, *args, internal=False, ran=ran) -> object:
            ran.append((self, sql, args))
            return await real(self, op, sql, *args, internal=internal)
        monkeypatch.setattr(uow.Tx, "_run", spy)
        _record_prologues(monkeypatch, ran)
        page = await browse(p, org, "fold", ["fold", *kids], limit=10)
        monkeypatch.setattr(uow.Tx, "_run", real)
        assert [r["id"] for r in page["rows"]] == kids[:10] and page["total"] == 40 and page.get("totalCapped"), (width, page["total"], page.get("totalCapped"))
        assert all(any(x is t and q is uow.PROLOGUE_READ for x, q, _ in ran) for t in {id(t): t for t, _, _ in ran}.values()), "a unit replayed without its prologue"
        read[width] = sum(await _page_rows_read(org, ran, FIRST_PAGE_READS))
    assert read[3000] <= 250 and read[3000] < read[300] + 50, read


async def test_a_page_read_in_a_callers_transaction_leaves_its_settings_as_they_were(pg_db) -> None:
    """A page's windows are read with sorts, sequential and bitmap scans and JIT off (``kgl.PAGE_PROFILE``): in the page's transaction (here a caller's) all four are put back after the read, so what runs next plans as
    it would have."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 8, readable_kids=KIDS)
    with ctx(org):
        t = await p.begin_transaction([], [])
        try:
            await p._q(lambda tx: tx.fetchval("SELECT set_config('jit', 'on', true)"), t)
            page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=KIDS, limit=3, transaction=t)
            got = await p._q(lambda tx: tx.fetchrow("SELECT current_setting('enable_sort') AS s, current_setting('enable_seqscan') AS q, "
                                                    "current_setting('enable_bitmapscan') AS b, current_setting('jit') AS j"), t)
        finally:
            await p.rollback_transaction(t)
    assert page["rows"] and tuple(got.values()) == ("on", "on", "on", "on"), dict(got)



async def _root_chain_tops(p, pg_db, org: str) -> list[str]:
    """80 record groups under the App that the viewer may not open, each with a folder and four records in it; the viewer holds two records of each (160 chain-tops under the
    App) and a folder of its own hanging from the App. The grants, for ``browse_app``."""
    groups = [f"g{j:02d}" for j in range(80)]
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org}], "apps")
        await p.batch_upsert_nodes([{"_key": g, "groupName": f"Group {g}", "connectorId": "app1", "orgId": org, "accessRule": "OPEN", "permissionModel": "RECORD_LEVEL"}
                                    for g in groups], "recordGroups")
        recs = [{"_key": "mine", "recordName": "m mine", "mimeType": "application/vnd.folder"}]
        rel, inh, bel = [edge("app1", "apps", "mine", "records", relationshipType="PARENT_CHILD")], [], []
        for k, g in enumerate(groups):
            recs.append({"_key": f"{g}f", "recordName": f"Folder {g}", "mimeType": "application/vnd.folder"})
            rel += [edge("app1", "apps", g, "recordGroups", relationshipType="PARENT_CHILD"), edge(g, "recordGroups", f"{g}f", "records", relationshipType="PARENT_CHILD")]
            inh.append(edge(f"{g}f", "records", g, "recordGroups"))
            for i in range(4):
                r = f"{g}r{i}"
                recs.append({"_key": r, "recordName": f"{'azby'[i]} {k:02d}", "updatedAtTimestamp": 1_000 + (k * 7 + i * 13) % 50})      # names and times that interleave the groups
                rel.append(edge(f"{g}f", "records", r, "records", relationshipType="PARENT_CHILD"))
                inh.append(edge(r, "records", f"{g}f", "records"))
                bel.append(edge(r, "records", g, "recordGroups"))
        await p.batch_upsert_nodes([{**r, "connectorId": "app1", "orgId": org, "recordType": "FILE", "origin": "CONNECTOR"} for r in recs], "records")
        await p.batch_create_edges(rel, "nodeRelations")
        await p.batch_create_edges(inh, "inheritPermissions")
        await p.batch_create_edges(bel, "belongsTo")
        await p.batch_upsert_nodes([{"_key": "u1", "orgId": org, "email": "u@example.com"}], "users")
        await p.batch_create_edges([edge("u1", "users", "app1", "apps")], "userAppRelation")
        granted = ["mine", *(f"{g}r{i}" for g in groups for i in (0, 3))]
        await p.batch_create_edges([edge("u1", "users", i, "records", type="USER", role="READER") for i in granted], "permission")
    await flip(pg_db, org)
    await _admin("UPDATE kg.projection_state SET mode = 'shadow' WHERE org_id = $1 AND app_sk <> 0", org)      # the connector's change log is draining: the walk decides
    return granted


@pytest.mark.parametrize("sort_field", ["name", "updatedAt"])
async def test_a_browse_of_the_app_kg_does_not_serve_decides_its_chain_tops_a_window_at_a_time_and_pages_the_same_rows(pg_db, monkeypatch, sort_field) -> None:
    """The walk places 160 chain-tops under the App. With no time left (BUDGET_S 0) each request decides one window of the grants in the page's order, never every grant, and a
    page ends where its decided grants end: its total is capped and the next page resumes there. Paged at 3, 7 or 50 rows, the browse lists the rows the walk lists with all the
    time it needs, each once and in order."""
    exact_totals(monkeypatch)
    p, org = prov(pg_db), new_org()
    granted = await _root_chain_tops(p, pg_db, org)

    async def pages(size: int) -> list[str]:
        seen, after = [], None
        for _ in range(200):
            page = await browse_app(p, org, "app1", granted, limit=size, after=after, sort_field=sort_field)
            seen += [r["id"] for r in page["rows"]]
            if not page["hasMore"]:
                return seen
            last = page["rows"][-1] if page["rows"] else None
            after = page.get("resume") or {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        raise AssertionError("the browse did not end")
    monkeypatch.setattr(kh_browse, "BUDGET_S", 3600.0)
    whole = await browse_app(p, org, "app1", granted, limit=500, sort_field=sort_field)
    expected = [r["id"] for r in whole["rows"]]
    assert len(expected) == 161 and not whole["hasMore"], expected
    edge = {k: whole["rows"][10][k] for k in ("nullRank", "sortKey", "id")}
    later = await browse_app(p, org, "app1", granted, limit=500, after=edge, sort_field=sort_field)      # every grant past the boundary decided, those before it left out
    assert [r["id"] for r in later["rows"]] == expected[11:] and (later.get("totalCapped") is True or later["total"] == 161), (later["total"], later.get("totalCapped"))
    asked: list[int] = []
    real = kh_browse.KhBrowseMixin._kh_v3_chain_top_groups

    async def counted(self, app_id, org_id, granted_ids, only_group, transaction) -> object:
        asked.append(len(granted_ids))
        return await real(self, app_id, org_id, granted_ids, only_group, transaction)
    monkeypatch.setattr(kh_browse.KhBrowseMixin, "_kh_v3_chain_top_groups", counted)
    monkeypatch.setattr(kh_browse, "BUDGET_S", 0.0)
    first = await browse_app(p, org, "app1", granted, limit=3, sort_field=sort_field)
    assert asked == [kh_browse._first_window(3)] and first["totalCapped"] is True and first["hasMore"], (asked, first.get("total"))
    for after, rows in ((None, expected[:3]), (edge, expected[11:14])):      # an exact total counts them all, those before the boundary too
        exact = await browse_app(p, org, "app1", granted, limit=3, after=after, sort_field=sort_field, exact_total=True)
        assert ([r["id"] for r in exact["rows"]], exact["total"], bool(exact.get("totalCapped"))) == (rows, 161, False)
    for size in (3, 7, 50):
        assert await pages(size) == expected, size


@pytest.mark.parametrize("opens", ["few", "three", "all"])
async def test_a_connector_with_more_top_level_groups_than_the_hold_lists_what_it_does_held_whole(pg_db, monkeypatch, opens: str) -> None:
    """80 groups and a folder under the App. ``few``: the viewer may open the folder and no group, and 160 records of the groups are its chain-tops; ``three``: three groups; ``all``: every one.
    Held whole, held with the children the viewer may open alone, and read in windows, the connector lists, orders, pages and counts the same, and so does its sidebar."""
    import app.core.db.uow as uow
    p, org = prov(pg_db), new_org()
    await _root_chain_tops(p, pg_db, org)
    user, groups = ("u2", 3) if opens == "three" else ("u1", 80 if opens == "all" else 0)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "u2", "orgId": org, "email": "u2@example.com"}], "users")
        await p.batch_create_edges([edge("u2", "users", "app1", "apps")], "userAppRelation")
        await p.batch_create_edges([edge(user, "users", f"g{j:02d}", "recordGroups", type="USER", role="READER") for j in range(groups)], "permission")
    await flip(pg_db, org)
    await _admin("UPDATE kg.projection_state SET mode = 'enforce' WHERE org_id = $1 AND app_sk <> 0", org)      # the seed leaves it to the walk
    sites: list[str] = []
    real = uow.Tx._run

    async def spy(self, op, sql, *args, internal=False) -> object:
        if at := re.search(r"pipeshub:(\S+)", sql[:80]):
            sites.append(at.group(1))
        return await real(self, op, sql, *args, internal=internal)
    monkeypatch.setattr(uow.Tx, "_run", spy)

    async def pages(field: str, way: str, **kw) -> list:
        out, after = [], None
        for _ in range(20):
            with ctx(org):      # the viewer's grants from kg, as the app asks
                page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=[user], gated_app_ids=["app1"], granted_ids=None, user_key=user, limit=20, flatten=False,
                                                                   start_id="app1", start_type="app", include_scope=True, sort_field=field, sort_dir=way, after=after, **kw)
            out.append(([(r["id"], r["hasChildren"]) for r in page["rows"]], page["total"], page["counts"], page.get("totalCapped"), page["hasMore"]))
            if not page["hasMore"]:
                return out
            last = page["rows"][-1]
            after = {"nullRank": last["nullRank"], "sortKey": last["sortKey"], "id": last["id"]}
        raise AssertionError(out)
    asks = [(f, w, kw) for f in ("name", "updatedAt") for w in ("ASC", "DESC") for kw in ({}, {"filters": {"only_containers": True}})]
    whole = [await pages(f, w, **kw) for f, w, kw in asks]
    n = {"few": 161, "three": 3, "all": 81}[opens]
    assert [w[0][1] for w in whole] == [n, 1 if opens == "few" else n] * 4 and "kg.listing_page" not in sites, whole[0]
    # the hold, and whether the page is read in windows: of 241 children (few) or 81 the viewer may open 161, 3 or 81
    for hold, windows in {"few": ((161, False), (160, True), (100, False)), "three": ((3, False), (2, True)), "all": ((81, False), (80, True))}[opens]:
        monkeypatch.setattr(kh_browse, "BROWSE_HOLD", hold)
        sites.clear()
        assert [await pages(f, w, **kw) for f, w, kw in asks] == whole, hold
        assert ("kg.listing_page" in sites, "kg.browse_record_among" in sites) == (windows, opens != "few" and hold < 81), (hold, sorted(set(sites)))


async def test_a_browse_of_the_app_in_a_callers_transaction_lists_a_chain_top_that_moved_to_the_front_while_it_was_read(pg_db, monkeypatch) -> None:
    """A caller's own transaction (read committed) reads each statement at a new commit. A chain-top past the first window whose position changes to the front between the
    grants' order and the children's read would be in no window and before the page's resume position: there the root's chain-tops are walked whole, and the page lists it among its first rows."""
    p, org = prov(pg_db), new_org()
    granted = await _root_chain_tops(p, pg_db, org)
    whole = await browse_app(p, org, "app1", granted, limit=500, sort_field="updatedAt")
    moved = [r["id"] for r in whole["rows"] if r["id"] != "mine"][-1]      # past the first window of the grants (100 of 161)
    real = kh_browse.KhBrowseMixin._kh_v3_chain_top_groups
    done: list[bool] = []

    async def move_first(self, *a) -> object:
        if not done:      # after the grants' order is read, before the children are
            done.append(True)
            await _admin("UPDATE kg.records SET updated_ms = 1 WHERE org_id = $1 AND id = $2", org, moved)
        return await real(self, *a)
    monkeypatch.setattr(kh_browse.KhBrowseMixin, "_kh_v3_chain_top_groups", move_first)
    with ctx(org):
        tid = await p.begin_transaction([], [])
        try:
            page = await p.get_knowledge_hub_connector_page_v3(app_id="app1", org_id=org, grantee_ids=["u1"], gated_app_ids=["app1"], granted_ids=granted, limit=3, flatten=False,
                                                               start_id="app1", start_type="app", include_scope=True, sort_field="updatedAt", transaction=tid)
        finally:
            await p.rollback_transaction(tid)
    assert done and moved in [r["id"] for r in page["rows"]], [r["id"] for r in page["rows"]]


async def test_a_browse_of_an_app_that_places_no_chain_tops_reads_no_grant_order_and_keeps_its_total_exact(pg_db, monkeypatch) -> None:
    """In an App that opens everything (APP_LEVEL) no grant is a chain-top: the root's walk reads none of the grants' order, and a page past a boundary keeps its total exact
    (no grant is left out of it)."""
    p, org = prov(pg_db), new_org()
    granted = await _root_chain_tops(p, pg_db, org)
    with ctx(org):
        await p.batch_upsert_nodes([{"_key": "app1", "name": "Drive", "type": "DRIVE", "orgId": org, "permissionModel": "APP_LEVEL"}], "apps")
    asked: list[int] = []
    real = kh_browse.KhBrowseMixin._kh_v3_chain_top_groups

    async def counted(self, *a) -> object:
        asked.append(1)
        return await real(self, *a)
    monkeypatch.setattr(kh_browse.KhBrowseMixin, "_kh_v3_chain_top_groups", counted)
    whole = await browse_app(p, org, "app1", granted, limit=500)
    edge = {k: whole["rows"][-1][k] for k in ("nullRank", "sortKey", "id")}
    later = await browse_app(p, org, "app1", granted, limit=3, after=edge)
    assert whole["rows"] and not whole.get("totalCapped") and not asked, (len(whole["rows"]), asked)
    assert later["rows"] == [] and not later.get("totalCapped") and later["total"] == whole["total"], (later["total"], later.get("totalCapped"), whole["total"])


@pytest.mark.pg_table_lock           # analyses shared tables
async def test_the_arrows_and_the_count_test_large_arrays_as_hashed_sets_with_the_same_rows_less_planning_and_index_reads(pg_db, kg_statistics_held) -> None:
    """``listing_arrows`` and ``browse_count`` with class arrays of thousands (a large connector's), written through :func:`kgl.as_sets`: the same rows, less planning time
    (the planner no longer estimates each element), the org's rows and links still read by the nodes they ask about, and every large array tested through a hash of the set
    (a hashed SubPlan), so a node with thousands of children the classes deny costs about what it cost with constant arrays (read through a one-row subquery instead, each
    child's test walked the whole array: a count of 20k such children took 1.6 s for 6.5 ms)."""
    p, org = prov(pg_db), new_org()
    await seed_folder(p, pg_db, org, 400, readable_kids=KIDS[1:6])
    # as in the test above: the folder's children also linked under g1, and most of the org's rows elsewhere, so that a read of the org's range costs what it would
    await _admin("INSERT INTO kg.links (org_id, parent_sk, kind, child_sk) SELECT r.org_id, g.sk, 1, r.sk FROM kg.records r JOIN kg.node_keys g ON g.org_id = r.org_id AND g.coll = 2 AND g.id = 'g1' "
                 "WHERE r.org_id = $1 AND r.parent_sk IS NOT NULL", org)
    await _admin("INSERT INTO kg.records (org_id, sk, coll, id, kind, app_sk, parent_sk, name_sort, updated_ms) SELECT $1, 70000000 + g, 3, 'other' || g, 3, a.sk, h.sk, "
                 "convert_to('other' || g, 'UTF8'), g FROM generate_series(1, 4000) g "
                 "JOIN kg.node_keys a ON a.org_id = $1 AND a.coll = 1 AND a.id = 'app1' JOIN kg.node_keys h ON h.org_id = $1 AND h.coll = 2 AND h.id = 'hid'", org)
    # and a wide node: 3,000 stamped children of c0001 (copies of c0000's row) whose class no array holds, each tested by the class arrays and denied
    await _admin("INSERT INTO kg.records SELECT (jsonb_populate_record(r, jsonb_build_object('sk', 71000000 + g, 'id', 'deny' || g, 'class_id', 999999999, 'parent_sk', p.sk))).* "
                 "FROM kg.records r JOIN kg.node_keys p ON p.org_id = r.org_id AND p.coll = 3 AND p.id = 'c0001', generate_series(1, 3000) g WHERE r.org_id = $1 AND r.id = 'c0000'", org)
    from asyncpg import connect
    con = await connect(os.environ["PG_ADMIN_URL"])
    try:
        await con.execute("; ".join(f"ANALYZE {t}" for t in KG_TABLES))
        key = {r["id"]: r["sk"] for r in await con.fetch("SELECT id, sk FROM kg.node_keys WHERE org_id = $1 AND id = ANY($2::text[])", org, ["fold", "app1", "g1", "c0001", "c0007"])}
        classes = sorted({r["class_id"] for r in await con.fetch("SELECT class_id FROM kg.records WHERE org_id = $1 AND class_id IS NOT NULL AND class_id <> 999999999", org)})
        assert classes, "the seed stamped no class"
        far = 10**12
        plain, own = sorted([*classes, *range(far, far + 20_000)]), sorted([*classes, *range(2 * far, 2 * far + 5_000)])
        unvouched, granted = list(range(3 * far, 3 * far + 2_000)), sorted([*KIDS[1:6], *(f"x{i}" for i in range(1_000))])
        hidden = key["app1"]      # the hiding connector: each row is decided by its own ancestors (no array of hidden rows)
        statements = []
        for at, asked in (("page", [key["fold"], key["g1"], *range(5 * far, 5 * far + 40)]), ("wide", [key["c0001"]])):
            q = kgl.Params([org, asked, hidden])
            admit = kgl.class_admit("c", q, {"plain": plain, "own": own, "unvouched": unvouched, "granted": granted, "walked": set()})
            statements.append((f"arrows {at}", kgl.arrows_sql(admit, kgl.undecided_child(q, unvouched, key["app1"])), q.values))
        for start in ("fold", "app1", "g1", "c0001"):
            links = [r["child_sk"] for r in await con.fetch(kgl.LINKED_CHILDREN, org, key[start], kgl.LINKS_MAX + 1, hidden)]
            c, where = kh_listing.where_of(org, key["app1"], {}, {}, hidden, browse=True)
            c.values[1], c.values[2] = key[start], 10_001
            cl = c.add(links) if links else None
            sql = kgl.browse_count_sql(where, c.add(plain), c.add(own), c.add(granted), c.add(unvouched), c.add(key["app1"]), cl)
            statements.append((f"count {start}", sql, c.values))
        for name, sql, args in statements:
            sets = kgl.as_sets(sql, args)
            assert sets.count("IN (SELECT unnest($") >= 4, f"{name}: {sets}"
            got = [sorted(tuple(r) for r in await con.fetch(s, *args)) for s in (sql, sets)]
            assert got[0] == got[1], f"{name}: {got}"
            assert got[0] or name in ("count app1", "count c0001"), name      # none: the App's own children (this seed has none), the wide node's (all denied)
            planned, ran = [], []
            for s in (sql, sets):
                plans = [json.loads(await con.fetchval("EXPLAIN (ANALYZE, SUMMARY, FORMAT JSON) " + s, *args))[0] for _ in range(3)]
                planned.append(min(pl["Planning Time"] for pl in plans))
                ran.append(min(pl["Execution Time"] for pl in plans))
            assert planned[1] < planned[0], f"{name}: planning {planned[0]:.1f} ms with constant arrays, {planned[1]:.1f} ms as sets"
            assert ran[1] < 4 * ran[0] + 20, f"{name}: execution {ran[0]:.1f} ms with constant arrays, {ran[1]:.1f} ms as sets"
            text = "\n".join(r[0] for r in await con.fetch("EXPLAIN " + sets, *args))
            assert "hashed SubPlan" in text and not re.search(r"ANY \(\(InitPlan \d+\)", text), f"{name}: a large array is not tested through a hash:\n{text}"
            await con.execute("SET enable_seqscan = off")
            plan = json.loads(await con.fetchval("EXPLAIN (FORMAT JSON) " + sets, *args))
            await con.execute("RESET enable_seqscan")
            seq = [n["Relation Name"] for n in _nodes(plan) if n.get("Node Type") == "Seq Scan" and n.get("Relation Name") in ("records", "links", "node_keys")]
            assert not seq, f"{name}: sequential scan of {seq}"
            loose = plan_gate.unkeyed(plan, ("records", "links"), NODE_COND.pattern)
            assert not loose, f"{name}: reads without the node in its index condition: {loose}"
    finally:
        await con.close()
